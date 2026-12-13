"""上下文裁剪（agent_engine/memory/context.py）的单元测试。

这个函数错了**不会报错**，只会让模型悄悄少看一段历史，
所以每条边界都要单独锁住：切点不能切在工具调用中间、
不能改动调用方的列表（那份还要拿去落库和回放）。
"""
import unittest
from unittest.mock import patch

import agent_engine.graph.react as agent_mod
from agent_engine.memory.context import (
    CUT_RUNG_TURNS,
    MAX_HISTORY_CHARS,
    TOOL_BODY_KEEP_CHARS,
    _quantize_start,
    _user_indexes,
    keep_recent,
    prune_tool_bodies,
)


def _user(text: str) -> dict:
    return {"role": "user", "content": text}


def _assistant_with_tool(name: str = "query", arguments: str = "{}",
                         call_id: str = "c1") -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": arguments},
        }],
    }


def _tool(result: str, call_id: str = "c1") -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": result}


def _turn(n: int, tool_chars: int = 500) -> list[dict]:
    """一轮完整对话：用户问一句、调一次工具、返回一大段。"""
    return [
        _user(f"第{n}个问题"),
        _assistant_with_tool(name="query", arguments="SELECT 1", call_id=f"c{n}"),
        _tool("结" * tool_chars, call_id=f"c{n}"),
    ]


def _ordinal_of(messages: list[dict], index: int) -> int:
    """某个消息下标是第几句用户发言（从 0 数）。"""
    return _user_indexes(messages).index(index)


class KeepRecentTest(unittest.TestCase):
    def test_under_budget_keeps_everything(self):
        """没超上限时一个字都不动——短会话完全不受影响。"""
        messages = [_user("你好"), {"role": "assistant", "content": "你好"}]
        self.assertEqual(keep_recent(messages, max_chars=100), messages)

    def test_over_budget_starts_at_a_user_message(self):
        """超上限时变短，且第一条必须是用户发言。"""
        messages = [_user("问一"), _assistant_with_tool(arguments="x" * 100),
                    _tool("结果"), _user("问二")]
        kept = keep_recent(messages, max_chars=10)
        self.assertLess(len(kept), len(messages))
        self.assertEqual(kept[0]["role"], "user")

    def test_cut_never_lands_inside_a_tool_exchange(self):
        """切点落在工具返回上时，必须挪到下一句用户发言。

        否则历史里会出现一条找不到 tool_call_id 的 role="tool"，
        服务商直接返回 400——这是按条数截断最容易踩的坑。
        """
        messages = [_user("旧问题"), _assistant_with_tool(),
                    _tool("旧结果" * 30), _user("新问题"),
                    _assistant_with_tool(), _tool("新结果" * 20)]
        kept = keep_recent(messages, max_chars=20)
        self.assertEqual(kept[0]["role"], "user")
        self.assertEqual(kept[0]["content"], "新问题")
        # 保留段里不能出现「有 tool 结果却缺调用」的孤立消息
        self.assertNotEqual(kept[0]["role"], "tool")

    def test_original_list_is_not_modified(self):
        """调用方还拿着完整历史去落库，这里绝不能就地删改。"""
        messages = [_user("一"), _tool("x" * 200), _user("二")]
        before = list(messages)
        kept = keep_recent(messages, max_chars=10)
        self.assertEqual(messages, before)
        self.assertIsNot(kept, messages)

    def test_no_user_message_falls_back_to_full_history(self):
        """整段历史里一句用户发言都没有：宁可多发，也不要清空上下文。"""
        messages = [_tool("x" * 200), _tool("y" * 200)]
        self.assertEqual(keep_recent(messages, max_chars=10), messages)

    def test_empty_stays_empty(self):
        self.assertEqual(keep_recent([], max_chars=10), [])

    def test_tool_arguments_count_toward_the_budget(self):
        """模型给出的工具参数也算体积：参数可能是很长的一段 SQL。"""
        messages = [
            _user("一"),
            _assistant_with_tool(arguments="SELECT " + "a" * 500),
            _tool("结果"),
            _user("二"),
        ]
        self.assertEqual(len(keep_recent(messages, max_chars=100)), 1)


class QuantizedCutTest(unittest.TestCase):
    """切点必须落在「档位」上。

    每轮都把切点往前挪一格，发出去的消息前缀就每轮都不同，
    服务商的前缀缓存一次都命中不了——省的是字符，花的是全价。
    """

    def test_snaps_up_to_the_next_rung(self):
        messages = [_user(f"q{i}") for i in range(10)]      # 用户发言连排，便于定位
        self.assertEqual(_quantize_start(messages, 5), 8)   # 第 5 句上取整到第 8 句
        self.assertEqual(_quantize_start(messages, 8), 8)   # 已在档位上：不动

    def test_falls_back_when_there_is_no_rung_left(self):
        """剩下的轮数不够一档时不量化——量化会切到不存在的下标。"""
        messages = [_user(f"q{i}") for i in range(8)]       # 只到第 7 句
        self.assertEqual(_quantize_start(messages, 7), 7)
        self.assertEqual(_quantize_start(messages, 5), 5)   # 第 8 句不存在，退回原切点

    def test_cut_always_lands_on_a_rung(self):
        messages = []
        for n in range(30):
            messages += _turn(n)

        for extra in range(6):
            kept = keep_recent(messages, max_chars=4000)
            self.assertGreater(len(kept), 0)
            start = len(messages) - len(kept)
            self.assertEqual(messages[start]["role"], "user")
            self.assertEqual(_ordinal_of(messages, start) % CUT_RUNG_TURNS, 0)
            messages = messages + _turn(100 + extra)

    def test_cut_does_not_move_every_turn(self):
        """连续 6 轮里切点最多动两三次，不是每次都动——这才有缓存可命中的前缀。"""
        messages = []
        for n in range(30):
            messages += _turn(n)

        cuts = []
        for extra in range(6):
            cuts.append(len(messages) - len(keep_recent(messages, max_chars=4000)))
            messages = messages + _turn(100 + extra)

        self.assertLessEqual(len(set(cuts)), 3, f"切点每轮都在动：{cuts}")


class PruneToolBodiesTest(unittest.TestCase):
    """老的工具正文换成「头 + 省略标记 + 尾」，最近几轮与用户发言不动。"""

    def _history(self, long_chars: int = TOOL_BODY_KEEP_CHARS * 3) -> list[dict]:
        return [
            _user("一"), _assistant_with_tool(call_id="c1"), _tool("A" * long_chars, "c1"),
            _user("二"), _assistant_with_tool(call_id="c2"), _tool("B" * 100, "c2"),
            _user("三"),
        ]

    def test_old_tool_body_is_pruned_to_head_and_tail(self):
        messages = self._history()
        pruned = prune_tool_bodies(messages)
        body = pruned[2]["content"]

        self.assertLess(len(body), len(messages[2]["content"]))
        self.assertIn("省略", body)
        self.assertTrue(body.startswith("A" * 1500), "开头要原样保留")
        self.assertTrue(body.endswith("A" * 500), "结尾要原样保留")

    def test_tool_call_id_is_never_touched(self):
        """改了 tool_call_id，模型就对不上这次调用，服务商直接 400。"""
        pruned = prune_tool_bodies(self._history())
        self.assertEqual(pruned[2]["tool_call_id"], "c1")
        self.assertEqual(pruned[2]["role"], "tool")

    def test_recent_turns_are_left_alone(self):
        """最近两轮的返回不动：模型正在用它们。"""
        pruned = prune_tool_bodies(self._history())
        self.assertEqual(pruned[5]["content"], "B" * 100)

    def test_original_list_is_not_modified(self):
        messages = self._history()
        before = list(messages)
        prune_tool_bodies(messages)
        self.assertEqual(messages, before)
        self.assertEqual(len(messages[2]["content"]), TOOL_BODY_KEEP_CHARS * 3)

    def test_short_tool_body_is_untouched(self):
        messages = [
            _user("一"), _assistant_with_tool(call_id="c1"), _tool("A" * 500, "c1"),
            _user("二"), _user("三"),
        ]
        self.assertEqual(prune_tool_bodies(messages), messages)


class _Delta:
    def __init__(self, content=None):
        self.content = content
        self.tool_calls = None
        self.reasoning_content = None


class _Chunk:
    def __init__(self, delta):
        self.choices = [type("Choice", (), {"delta": delta})()]
        self.usage = None


class RunAgentWiringTest(unittest.TestCase):
    """接线测试：光有 keep_recent 不够，run_agent 里那行调用被删掉就白做了。"""

    def test_run_agent_sends_only_the_recent_tail(self):
        seen = []

        class Completions:
            def create(self, **kwargs):
                seen.append(kwargs)
                return iter([_Chunk(_Delta("好")), _Chunk(_Delta(None))])

        class Client:
            def __init__(self, *args, **kwargs):
                self.chat = type("Chat", (), {"completions": Completions()})()

        history = [
            _user("旧"),
            {"role": "tool", "tool_call_id": "c1", "content": "x" * (MAX_HISTORY_CHARS + 5000)},
            _user("新"),
        ]
        cfg = {"base_url": "http://x", "api_key": "k", "model": "m"}
        with patch.object(agent_mod, "OpenAI", Client):
            list(agent_mod.run_agent(history, cfg))

        sent = seen[0]["messages"]
        self.assertEqual(sent[0]["role"], "system")
        self.assertEqual(sent[-1]["content"], "新")
        self.assertNotIn("x" * 100, [m.get("content") for m in sent],
                         "超长的旧工具返回不该再发出去")

    def test_run_agent_prunes_old_tool_bodies(self):
        """修剪也得真接上，否则 prune_tool_bodies 写了等于没写。"""
        seen = []

        class Completions:
            def create(self, **kwargs):
                seen.append(kwargs)
                return iter([_Chunk(_Delta("好")), _Chunk(_Delta(None))])

        class Client:
            def __init__(self, *args, **kwargs):
                self.chat = type("Chat", (), {"completions": Completions()})()

        history = [
            _user("旧"),
            _assistant_with_tool(call_id="c1"),
            {"role": "tool", "tool_call_id": "c1", "content": "x" * 30000},
            _user("中"),
            _assistant_with_tool(call_id="c2"),
            {"role": "tool", "tool_call_id": "c2", "content": "y" * 50},
            _user("新"),
        ]
        cfg = {"base_url": "http://x", "api_key": "k", "model": "m"}
        with patch.object(agent_mod, "OpenAI", Client):
            list(agent_mod.run_agent(history, cfg))

        bodies = [m.get("content") or "" for m in seen[0]["messages"]]
        self.assertTrue(any("省略" in body for body in bodies), "老工具正文应当被修剪")
        self.assertFalse(any(len(body) > 5000 for body in bodies), "不该再有整段三万字发出去")


if __name__ == "__main__":
    unittest.main()

