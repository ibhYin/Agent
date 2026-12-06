"""ReAct 思考（thought）提取与事件流测试。

验证三种思考来源：
1. 原生 reasoning_content（推理模型）
2. "Thought:" 文本前缀（普通模型英文）
3. "思考：" 文本前缀（中文）

以及配套的：思考要从正文剥离、私有字段发送前要剥掉、thought 事件出现在
tool_start 之前。
"""
import unittest
from unittest.mock import patch

import agent_engine.agent as agent_mod


class _Delta:
    def __init__(self, content=None, tool_calls=None, reasoning_content=None):
        self.content = content
        self.tool_calls = tool_calls
        self.reasoning_content = reasoning_content


class _Chunk:
    def __init__(self, delta):
        self.choices = [type("Choice", (), {"delta": delta})()]


class _ToolCall:
    def __init__(self, index, call_id, name, arguments):
        self.index = index
        self.id = call_id
        self.function = type("Fn", (), {"name": name, "arguments": arguments})()


def _client(rounds):
    """可控多轮假客户端。"""
    state = {"i": 0}

    class Completions:
        def create(self, **kwargs):
            data = rounds[min(state["i"], len(rounds) - 1)]
            state["i"] += 1
            return iter(data)

    class Client:
        def __init__(self, *a, **k):
            self.chat = type("Chat", (), {"completions": Completions()})()

    return Client


CFG = {"base_url": "http://x", "api_key": "k", "model": "m"}


class ThoughtHelperTest(unittest.TestCase):
    def test_native_reasoning_wins(self):
        self.assertEqual(agent_mod._extract_thought("正文", "原生思考"), "原生思考")

    def test_english_thought_prefix(self):
        content = "Thought: 先看有哪些表。\n\n我来查"
        self.assertEqual(agent_mod._extract_thought(content, ""), "先看有哪些表。")

    def test_chinese_thought_prefix(self):
        content = "思考：需要确认单位。\n然后查"
        self.assertEqual(agent_mod._extract_thought(content, ""), "需要确认单位。")

    def test_strip_removes_thought_from_content(self):
        content = "Thought: 先看表。\n\n我来查"
        stripped = agent_mod._strip_thought_prefix(content)
        self.assertNotIn("先看表", stripped)
        self.assertIn("我来查", stripped)

    def test_no_thought_returns_empty(self):
        self.assertEqual(agent_mod._extract_thought("直接回答", ""), "")
        self.assertEqual(agent_mod._strip_thought_prefix("直接回答"), "直接回答")

    # ---------- 第三条来源：调工具那一轮的正文本身就是思考 ----------

    def test_plain_content_becomes_thought_when_calling_tool(self):
        """普通模型不写 Thought: 前缀时，调工具那轮的正文仍是思考。

        这是 ReAct 的语义：本轮要调工具，模型说的话就不是在回答用户，
        而是"我打算怎么做"。早先只有 reasoning_content 和 Thought: 两条路，
        普通模型因此永远产不出 thought，右栏的思考块时有时无。
        """
        thought, rest = agent_mod._resolve_thought(
            "我会用计算工具来算这个表达式。", "", has_tool_calls=True)
        self.assertEqual(thought, "我会用计算工具来算这个表达式。")
        self.assertEqual(rest, "")

    def test_plain_content_is_not_thought_without_tool_calls(self):
        """没有工具调用时，正文是答案，绝不能当思考吞掉。"""
        thought, rest = agent_mod._resolve_thought(
            "答案是 56", "", has_tool_calls=False)
        self.assertEqual(thought, "")
        self.assertEqual(rest, "答案是 56")

    def test_native_reasoning_keeps_content_intact(self):
        """有 reasoning_content 时不从正文里摘东西——正文本来就不含思考。"""
        thought, rest = agent_mod._resolve_thought(
            "我来算一下", "原生思考", has_tool_calls=True)
        self.assertEqual(thought, "原生思考")
        self.assertEqual(rest, "我来算一下")

    def test_prefix_keeps_the_rest_of_content(self):
        """Thought: 前缀只摘前缀那一行，后半句留在正文里。"""
        thought, rest = agent_mod._resolve_thought(
            "Thought: 先看有哪些表。\n我来查", "", has_tool_calls=True)
        self.assertEqual(thought, "先看有哪些表。")
        self.assertEqual(rest, "我来查")

    def test_sanitize_removes_private_field(self):
        msg = {"role": "assistant", "content": "x", "tool_calls": [], "reasoning": "思考"}
        out = agent_mod._sanitize_for_llm(msg)
        self.assertNotIn("reasoning", out)
        self.assertIn("content", out)
        self.assertIn("tool_calls", out)


class ThoughtEventTest(unittest.TestCase):
    def _run(self, rounds):
        with patch.object(agent_mod, "OpenAI", _client(rounds)):
            return list(agent_mod.run_agent(
                [{"role": "user", "content": "hi"}], CFG))

    def test_reasoning_content_emits_thought_before_tool(self):
        rounds = [
            [_Chunk(_Delta(reasoning_content="我先查表结构",
                           tool_calls=[_ToolCall(0, "c1", "calculate", '{"expression":"1+1"}')]))],
            [_Chunk(_Delta(content="结果是 2"))],
        ]
        events = self._run(rounds)
        types = [e["type"] for e in events]
        self.assertIn("thought", types)
        # thought 必须出现在 tool_start 之前
        thought_idx = types.index("thought")
        tool_idx = types.index("tool_start")
        self.assertLess(thought_idx, tool_idx)
        thought = next(e for e in events if e["type"] == "thought")
        self.assertEqual(thought["content"], "我先查表结构")

    def test_thought_prefix_emits_thought_and_strips_content(self):
        rounds = [
            [_Chunk(_Delta(content="Thought: 先算一下。\n",
                           tool_calls=[_ToolCall(0, "c1", "calculate", '{"expression":"1+1"}')]))],
            [_Chunk(_Delta(content="结果是 2"))],
        ]
        events = self._run(rounds)
        thought = next(e for e in events if e["type"] == "thought")
        self.assertEqual(thought["content"], "先算一下。")

        # 落库的 assistant 消息：reasoning 字段有值，content 已剥离 Thought
        assistant = next(e for e in events if e["type"] == "message" and e["message"]["role"] == "assistant")
        self.assertEqual(assistant["message"]["reasoning"], "先算一下。")
        self.assertNotIn("先算一下", assistant["message"]["content"] or "")

    def test_no_tools_plain_answer_has_no_thought(self):
        rounds = [[_Chunk(_Delta(content="你好"))]]
        events = self._run(rounds)
        self.assertNotIn("thought", [e["type"] for e in events])
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-1]["content"], "你好")

    def test_plain_model_text_emits_thought_and_retracts_it(self):
        """端到端：不带 reasoning_content、不写前缀的模型也要有 thought。

        场景：模型说了句"我会用计算工具"，同时请求调工具。
        这句话应当变成 thought，并且标记 retract（中栏已流式显示过，要撤回）。
        """
        rounds = [
            [_Chunk(_Delta(content="我会用计算工具来算这个表达式。",
                           tool_calls=[_ToolCall(0, "c1", "calculate",
                                                 '{"expression":"1+1"}')]))],
            [_Chunk(_Delta(content="结果是 2"))],
        ]
        events = self._run(rounds)
        types = [e["type"] for e in events]

        thought = next(e for e in events if e["type"] == "thought")
        self.assertEqual(thought["content"], "我会用计算工具来算这个表达式。")
        self.assertTrue(thought["retract"], "这段文字已流进中栏，必须标记撤回")
        self.assertEqual(thought["remaining"], "")
        self.assertLess(types.index("thought"), types.index("tool_start"))

        # 落库的 assistant 消息：思考存进私有字段，正文不再重复它
        assistant = next(e for e in events
                         if e["type"] == "message" and e["message"]["role"] == "assistant")
        self.assertEqual(assistant["message"]["reasoning"], "我会用计算工具来算这个表达式。")
        self.assertIsNone(assistant["message"]["content"])

        # 最终回答不受影响
        self.assertEqual(events[-1]["content"], "结果是 2")

    def test_final_answer_never_marked_retract(self):
        """没有工具调用的那一轮，正文是答案，不能带 retract。"""
        rounds = [[_Chunk(_Delta(content="你好"))]]
        events = self._run(rounds)
        self.assertNotIn("thought", [e["type"] for e in events])
        self.assertEqual(events[-1]["content"], "你好")

    def test_silent_tool_call_gets_synthetic_thought(self):
        """模型一个字不说就发工具调用时，补一条思考，不让右栏空着。

        实测会遇到（同一模型不同温度下表现不同）：content 为 null，
        直接吐 tool_calls。此时若不补，用户看到的是"凭空冒出一次工具调用"，
        ReAct 的 Thought 环节就断了。
        """
        rounds = [
            [_Chunk(_Delta(tool_calls=[_ToolCall(0, "c1", "calculate",
                                                 '{"expression":"1+1"}')]))],
            [_Chunk(_Delta(content="结果是 2"))],
        ]
        events = self._run(rounds)
        thought = next(e for e in events if e["type"] == "thought")
        self.assertTrue(thought["synthetic"])
        self.assertIn("calculate", thought["content"])
        self.assertFalse(thought["retract"], "补记的思考不是从正文来的，不该撤回正文")

    def test_synthetic_thought_is_not_persisted_as_reasoning(self):
        """补记的思考不能写进历史的 reasoning 字段。

        否则历史回放会把它当成模型原话展示——那是伪造记录。
        """
        rounds = [
            [_Chunk(_Delta(tool_calls=[_ToolCall(0, "c1", "calculate",
                                                 '{"expression":"1+1"}')]))],
            [_Chunk(_Delta(content="结果是 2"))],
        ]
        events = self._run(rounds)
        assistant = next(e for e in events
                         if e["type"] == "message" and e["message"]["role"] == "assistant")
        self.assertNotIn("reasoning", assistant["message"])


class _Usage:
    def __init__(self, prompt_tokens, completion_tokens, total_tokens, cached_tokens=0):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.total_tokens = total_tokens
        # 支持前缀缓存的服务商会在 prompt_tokens_details 里返回命中数
        self.prompt_tokens_details = type("Details", (), {"cached_tokens": cached_tokens})()


class _UsageChunk:
    """流末尾那条 choices 为空、只带 usage 的分片。"""

    def __init__(self, usage):
        self.choices = []
        self.usage = usage


class UsageTest(unittest.TestCase):
    """token 统计：一次任务要发多轮请求，累加才是这个任务的真实成本。"""

    def _run_with(self, client_factory, messages=None):
        with patch.object(agent_mod, "OpenAI", client_factory):
            return list(agent_mod.run_agent(
                messages or [{"role": "user", "content": "hi"}], CFG))

    def test_usage_is_accumulated_across_rounds(self):
        """调工具的那一轮 + 最终回答那一轮，两轮都要计入。"""

        class Completions:
            state = {"i": 0}

            def create(self, **kwargs):
                i = self.state["i"]
                self.state["i"] += 1
                if i == 0:
                    return iter([
                        _Chunk(_Delta(tool_calls=[_ToolCall(0, "c1", "calculate",
                                                            '{"expression":"1+1"}')])),
                        _UsageChunk(_Usage(10, 5, 15)),
                    ])
                return iter([
                    _Chunk(_Delta(content="结果是 2")),
                    _UsageChunk(_Usage(20, 7, 27)),
                ])

        class Client:
            def __init__(self, *a, **k):
                self.chat = type("Chat", (), {"completions": Completions()})()

        events = self._run_with(Client)
        done = events[-1]
        self.assertEqual(done["type"], "done")
        self.assertEqual(done["usage"], {
            "prompt_tokens": 30, "completion_tokens": 12,
            "total_tokens": 42, "cached_tokens": 0})

    def test_cached_tokens_are_accumulated(self):
        """缓存命中数要能看出来——它是"档位式切点到底有没有生效"的唯一证据。"""
        class Completions:
            state = {"i": 0}

            def create(self, **kwargs):
                i = self.state["i"]
                self.state["i"] += 1
                if i == 0:
                    return iter([
                        _Chunk(_Delta(tool_calls=[_ToolCall(0, "c1", "calculate",
                                                            '{"expression":"1+1"}')])),
                        _UsageChunk(_Usage(500, 10, 510, 100)),
                    ])
                return iter([
                    _Chunk(_Delta(content="结果是 2")),
                    _UsageChunk(_Usage(500, 10, 510, 300)),
                ])

        class Client:
            def __init__(self, *a, **k):
                self.chat = type("Chat", (), {"completions": Completions()})()

        events = self._run_with(Client)
        self.assertEqual(events[-1]["usage"]["cached_tokens"], 400)

    def test_service_without_cache_field_reports_zero(self):
        """服务商不返回 prompt_tokens_details 时不能崩。"""
        rounds = [[_Chunk(_Delta(content="你好")), _UsageChunk(_Usage(3, 4, 7))]]
        events = self._run_with(_client(rounds))
        self.assertEqual(events[-1]["usage"]["cached_tokens"], 0)

    def test_done_event_carries_usage(self):
        rounds = [[_Chunk(_Delta(content="你好")), _UsageChunk(_Usage(3, 4, 7))]]
        events = self._run_with(_client(rounds))
        self.assertEqual(events[-1]["usage"]["total_tokens"], 7)

    def test_service_without_stream_options_falls_back(self):
        """兼容服务不认 stream_options 时会直接抛错，必须退回不带它的请求。

        这个参数在**线上聊天主路径**上：退回失败就等于整个对话挂了。
        """
        calls = []

        class Completions:
            def create(self, **kwargs):
                calls.append(dict(kwargs))
                if "stream_options" in kwargs:
                    raise TypeError("unexpected keyword argument 'stream_options'")
                return iter([_Chunk(_Delta(content="你好"))])

        class Client:
            def __init__(self, *a, **k):
                self.chat = type("Chat", (), {"completions": Completions()})()

        events = self._run_with(Client)
        self.assertEqual(len(calls), 2, "第一次带参失败，要再发一次不带参的")
        self.assertIn("stream_options", calls[0])
        self.assertNotIn("stream_options", calls[1])
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-1]["content"], "你好")

    def test_missing_usage_does_not_break_the_loop(self):
        """服务一个字都不返回 usage 时，done 事件仍要正常发出（全 0 而不是报错）。"""
        rounds = [[_Chunk(_Delta(content="你好"))]]
        events = self._run_with(_client(rounds))
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-1]["usage"]["total_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
