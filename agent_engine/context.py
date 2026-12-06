"""发送给模型前的上下文处理（只处理「发出去的那一份」）。

为什么要有这个模块：会话历史是**只增不减**的，而每一轮都把整段历史重发一遍，
于是 prompt 成本随轮数平方级增长，最后在某一轮撞上模型的上下文窗口，
表现为「聊到某天突然每句都报错」。这里给它一个上限。

按顺序做三件事（都在 run_agent 进入循环之前）：

1. ``prune_tool_bodies``：老的工具返回太长，换成「头 + 省略标记 + 尾」。
   体积大头是 ``role="tool"`` 的正文，而用户发言每句只有几十字符，
   **所以永远修剪工具正文，永远不动用户发言**。
2. ``keep_recent``：修剪完还是超预算，就从最老的一端丢掉整轮。
3. 切点按「档位」跳（``CUT_RUNG_TURNS``）：见 ``_quantize_start``。
   这一条不省字符，省的是钱——它让两次裁剪之间的 prompt 前缀完全不变，
   服务商的前缀缓存才可能命中。没有它，每轮切点前移一格，缓存一轮都命中不了。

三条硬规则：

- 切点必须落在用户发言上——绝不切在「工具调用 / 工具返回」中间，
  否则会出现找不到 tool_call_id 的孤立消息，服务商直接报 400
- 没超上限就原样返回，一个字都不动
- 返回新列表，绝不修改调用方的列表：那份还要拿去落库和回放

数据库与页面不受影响：ChatMessage 里存的仍是完整历史，`/chat/history`、
右栏回放读的都是那份原样的数据。被处理的只是「这次要发给模型的那一份」。
"""

MAX_HISTORY_CHARS = 20000      # 触发线，按字符计（未换算成 token，换算比因模型而异）
CUT_RUNG_TURNS = 4             # 切点只落在第 4k 句用户发言上；设为 1 即退化成逐格切

TOOL_BODY_KEEP_CHARS = 4000    # 工具正文超过这个长度才修剪
TOOL_BODY_HEAD_CHARS = 1500    # 修完保留的开头
TOOL_BODY_TAIL_CHARS = 500     # 修完保留的结尾
FRESH_TURNS = 2                # 最近几轮的工具结果不动：模型正在用

_OMITTED = "\n\n…（中间省略 {n} 字符，完整结果未再发送）…\n\n"


def _text_length(message: dict) -> int:
    """一条消息占多少字符：正文 + 工具调用的参数（模型给出的参数可能很长）。"""
    content = message.get("content")
    total = len(content) if isinstance(content, str) else 0
    for tool_call in message.get("tool_calls") or []:
        function = (tool_call or {}).get("function") or {}
        arguments = function.get("arguments")
        if isinstance(arguments, str):
            total += len(arguments)
    return total


def _user_indexes(messages: list[dict]) -> list[int]:
    """所有用户发言的下标，按出现顺序。切点与档位都以它为坐标。"""
    return [index for index, message in enumerate(messages)
            if message.get("role") == "user"]


def _tail_start(messages: list[dict], max_chars: int) -> int:
    """从尾部往前累加，返回能装进 max_chars 的最左下标；没超上限就返回 0。"""
    used = 0
    for index in range(len(messages) - 1, -1, -1):
        used += _text_length(messages[index])
        if used >= max_chars:
            return index
    return 0


def _align_to_user(messages: list[dict], start: int) -> int | None:
    """把切点挪到一句用户发言上；找不到（整段尾巴没有用户消息）就返回 None。"""
    while start < len(messages) and messages[start].get("role") != "user":
        start += 1
    if start < len(messages):
        return start
    # 抹到末尾都没碰上用户发言：退回最后一条用户发言，至少保住这一轮
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") == "user":
            return index
    return None


def _quantize_start(messages: list[dict], start: int) -> int:
    """把切点上取整到「档位」：每 CUT_RUNG_TURNS 句用户发言一档。

    为什么不是精确切在最省字符的位置：切点如果每轮都往前挪一格，
    发出去的消息前缀每轮都不同，服务商的前缀缓存**一次都命中不了**，
    相当于历史那部分每轮都按全价重付。上取整到档位之后，两档之间切点不动，
    前缀稳定、缓存能命中；代价是每次多丢掉不到一档的历史。

    档位用用户发言的序号算（而不是消息下标），因为只有这样切点才会
    永远落在用户发言上，不会把工具调用和返回拆散。

    档位不存在（剩下的轮数不够一档）时不做量化，直接用原来的切点——
    那只发生在会话尾部，影响很小。
    """
    if CUT_RUNG_TURNS <= 1:
        return start
    users = _user_indexes(messages)
    try:
        ordinal = users.index(start)
    except ValueError:
        return start
    rung = ((ordinal + CUT_RUNG_TURNS - 1) // CUT_RUNG_TURNS) * CUT_RUNG_TURNS
    if rung == ordinal or rung >= len(users):
        return start
    return users[rung]


def keep_recent(messages: list[dict], max_chars: int = MAX_HISTORY_CHARS) -> list[dict]:
    """只保留最近的一段历史。

    返回**新列表**（里面的消息对象仍是原来的，不复制也不修改）：
    调用方还要拿着完整历史去落库和回放，绝不能在这里改掉它的列表。
    """
    if not messages:
        return []

    start = _tail_start(messages, max_chars)
    if start <= 0:
        return list(messages)          # 没超上限：原样返回

    start = _align_to_user(messages, start)
    if start is None or start <= 0:
        # 没有可用的用户发言当切点：宁可多发，也不要清空上下文或切坏结构
        return list(messages)

    start = _quantize_start(messages, start)
    return list(messages[start:])


def _fresh_boundary(messages: list[dict], fresh_turns: int = FRESH_TURNS) -> int:
    """最近 fresh_turns 轮从哪条消息开始；这段之前的工具结果才可以修剪。"""
    users = _user_indexes(messages)
    if len(users) <= fresh_turns:
        return 0
    return users[-fresh_turns]


def prune_tool_bodies(messages: list[dict],
                      keep_chars: int = TOOL_BODY_KEEP_CHARS,
                      head_chars: int = TOOL_BODY_HEAD_CHARS,
                      tail_chars: int = TOOL_BODY_TAIL_CHARS,
                      fresh_turns: int = FRESH_TURNS) -> list[dict]:
    """把老的工具返回改成「头 + 省略标记 + 尾」，最近几轮不动。

    为什么按角色修剪而不是按新旧丢弃：一次查表几千字符，用户一句话几十字符。
    丢掉整轮会连同用户当初的要求一起丢掉（「都用中文」就是这么消失的），
    而工具返回的信息多数已经被助手写进回答了，正文本身重复度很高。

    只改 ``content``，``tool_call_id`` 一个字都不动——改了模型就对不上调用，
    服务商直接 400。用户发言、助手正文、工具参数一律不碰。
    """
    if not messages:
        return []

    boundary = _fresh_boundary(messages, fresh_turns)
    out = list(messages)
    changed = False
    for index in range(boundary):
        message = messages[index]
        if message.get("role") != "tool":
            continue
        content = message.get("content")
        if not isinstance(content, str) or len(content) <= keep_chars:
            continue
        omitted = len(content) - head_chars - tail_chars
        if omitted <= 0:
            continue
        pruned = dict(message)
        pruned["content"] = content[:head_chars] + _OMITTED.format(n=omitted) + content[-tail_chars:]
        out[index] = pruned
        changed = True

    return out if changed else list(messages)
