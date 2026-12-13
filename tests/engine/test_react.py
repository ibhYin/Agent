"""ReAct 思考（thought）提取与事件流测试。

验证三种思考来源：
1. 原生 reasoning_content（推理模型）
2. "Thought:" 文本前缀（普通模型英文）
3. "思考：" 文本前缀（中文）

以及配套的：思考要从正文剥离、私有字段发送前要剥掉、thought 事件出现在
tool_start 之前。
"""
import threading
import time
import unittest
from unittest.mock import patch

import openai

import agent_engine.graph.react as agent_mod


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


class _HttpError(Exception):
    """长得像 openai.APIStatusError 的异常：只靠 status_code 区分。"""

    def __init__(self, status):
        super().__init__(f"Error code: {status} - upstream says no")
        self.status_code = status


class _ConnError(openai.APIConnectionError):
    """连接层异常（SDK 的类，不需要自己拼 request 参数）。"""

    def __init__(self):
        # 用 agent 选定的那个 HTTP 模块：openai 2.x 是 httpx，3.x 是 httpx2，
        # 写死 httpx 在 3.x 的干净环境里会 ModuleNotFoundError（CI 曾挂在这里）
        httpx = agent_mod._http_module()
        super().__init__(request=httpx.Request("POST", "http://x"))


class RetryTest(unittest.TestCase):
    """指数退避重试：只重试临时性错误，等待带抖动且可被取消打断。"""

    def setUp(self):
        # 不真的睡：退避等待会让测试拖上好几秒
        patcher = patch.object(agent_mod.time, "sleep", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _client(self, outcomes):
        """outcomes：每次 create() 的结果，异常类会被抛出，列表被当作流返回。"""
        state = {"i": 0, "kwargs": []}

        class Completions:
            def create(self, **kwargs):
                state["kwargs"].append(kwargs)
                item = outcomes[min(state["i"], len(outcomes) - 1)]
                state["i"] += 1
                if isinstance(item, BaseException):
                    raise item
                # 列表 = 正常的分片流；其他可迭代对象 = 自定义的"坏流"
                return iter(item) if isinstance(item, list) else item

        class Client:
            def __init__(self, *a, **k):
                self.chat = type("Chat", (), {"completions": Completions()})()

        return Client, state

    def _run(self, outcomes):
        client, state = self._client(outcomes)
        with patch.object(agent_mod, "OpenAI", client):
            events = list(agent_mod.run_agent(
                [{"role": "user", "content": "hi"}], CFG))
        return events, state

    def test_transient_error_is_retried_then_succeeds(self):
        events, state = self._run([_HttpError(429), [_Chunk(_Delta(content="好了"))]])
        types = [e["type"] for e in events]
        self.assertEqual(types, ["checkpoint", "retry", "text_delta", "done"])
        self.assertEqual(len(state["kwargs"]), 2, "第一次 429，重试一次成功")
        retry = events[1]
        self.assertEqual((retry["attempt"], retry["max"]), (1, agent_mod.MAX_RETRIES))
        self.assertIn("429", retry["message"])

    def test_all_transient_status_codes_are_retried(self):
        for status in (408, 409, 500, 502, 503, 599):
            events, state = self._run([_HttpError(status), [_Chunk(_Delta(content="ok"))]])
            self.assertEqual(events[-1]["type"], "done", status)
            self.assertEqual(len(state["kwargs"]), 2, status)

    def test_connection_error_is_retried(self):
        # 没有 status_code 的连接层异常，按类名识别；用 SDK 真实的类
        httpx = agent_mod._http_module()

        request = httpx.Request("POST", "http://x/v1/chat/completions")
        for kind in (openai.APIConnectionError, openai.APITimeoutError):
            events, state = self._run([kind(request=request), [_Chunk(_Delta(content="ok"))]])
            self.assertEqual([e["type"] for e in events][:2], ["checkpoint", "retry"], kind.__name__)
            self.assertEqual(events[-1]["type"], "done", kind.__name__)

    def test_permanent_errors_are_not_retried(self):
        for status in (400, 401, 403, 404, 422):
            events, state = self._run([_HttpError(status)])
            self.assertEqual([e["type"] for e in events], ["checkpoint", "error"], status)
            self.assertNotIn("retry", [e["type"] for e in events], status)

    def test_400_falls_back_once_without_stream_options(self):
        """400 可能就是不认 stream_options：去掉参数重发一次，仍失败才报错。"""
        events, state = self._run([_HttpError(400)])
        self.assertEqual(len(state["kwargs"]), 2)
        self.assertIn("stream_options", state["kwargs"][0])
        self.assertNotIn("stream_options", state["kwargs"][1])

    def test_401_does_not_trigger_stream_options_fallback(self):
        """认证失败与参数无关，不能为了回退多发一次注定失败的请求。"""
        events, state = self._run([_HttpError(401)])
        self.assertEqual(len(state["kwargs"]), 1)

    def test_gives_up_after_max_retries(self):
        events, state = self._run([_HttpError(503)])
        retries = [e for e in events if e["type"] == "retry"]
        self.assertEqual(len(retries), agent_mod.MAX_RETRIES)
        self.assertEqual(len(state["kwargs"]), agent_mod.MAX_RETRIES + 1)
        self.assertEqual(events[-1]["type"], "error")
        self.assertIn("503", events[-1]["message"])

    def test_backoff_grows_and_stays_under_cap(self):
        e = _HttpError(503)
        delays = [agent_mod._retry_delay(e, n) for n in range(1, agent_mod.MAX_RETRIES + 1)]
        # 抖动范围是 [0.5x, 1x)：第 n 次的名义值是 base * 2^(n-1)
        base = agent_mod.RETRY_BASE_DELAY
        for n, d in enumerate(delays, start=1):
            nominal = base * (2 ** (n - 1))
            self.assertGreaterEqual(d, nominal * 0.5)
            self.assertLessEqual(d, nominal)
            self.assertLessEqual(d, agent_mod.RETRY_MAX_DELAY)
        self.assertLess(max(delays[:2]), max(delays[1:2]) * 2 + base)

    def test_retry_after_header_wins(self):
        class Response:
            headers = {"retry-after": "3"}

        e = _HttpError(429)
        e.response = Response()
        self.assertEqual(agent_mod._retry_delay(e, 1), 3.0)

    def test_retry_after_is_capped(self):
        class Response:
            headers = {"retry-after": "120"}

        e = _HttpError(429)
        e.response = Response()
        self.assertEqual(agent_mod._retry_delay(e, 1), agent_mod.RETRY_MAX_DELAY)

    def test_unparsable_retry_after_falls_back_to_backoff(self):
        class Response:
            headers = {"retry-after": "soon"}

        e = _HttpError(429)
        e.response = Response()
        self.assertIsNotNone(agent_mod._retry_delay(e, 1))

    def test_stream_breaking_before_first_chunk_is_retried(self):
        """create() 成功但一个分片都没到就断：等同发起失败，要重试。"""
        class BrokenStream:
            def __iter__(self):
                raise _ConnError()
                yield

        events, state = self._run([BrokenStream(), [_Chunk(_Delta(content="ok"))]])
        self.assertEqual(events[1]["type"], "retry")
        self.assertEqual(events[-1]["type"], "done")

    def test_stream_breaking_after_content_is_not_retried(self):
        """已经有文字流到中栏了再断：不重试（会重复显示同一段话），直接报错。"""
        class HalfStream:
            def __iter__(self):
                yield _Chunk(_Delta(content="写了一半"))
                raise _ConnError()

            def close(self):
                pass

        events, state = self._run([HalfStream()])
        types = [e["type"] for e in events]
        self.assertEqual(types, ["checkpoint", "text_delta", "error"])
        self.assertEqual(len(state["kwargs"]), 1)

    def test_unrelated_exception_in_stream_is_not_retried(self):
        class BadStream:
            def __iter__(self):
                raise ValueError("解析出错")
                yield

        events, state = self._run([BadStream()])
        self.assertEqual([e["type"] for e in events], ["checkpoint", "error"])
        self.assertEqual(len(state["kwargs"]), 1)

    def test_sdk_internal_retries_are_disabled(self):
        """SDK 自己也会重试；两层叠加不可控，必须关掉，由 run_agent 统一管。"""
        import inspect

        source = inspect.getsource(agent_mod._make_client)
        self.assertIn("max_retries=0", source)

    def test_http_module_matches_the_installed_openai(self):
        """选 HTTP 模块必须跟着 openai 的核心依赖走，不能被可选 extra 带偏。

        openai 3.x 核心依赖 httpx2，2.x 核心依赖 httpx，但 2.x 后期把
        `httpx2; extra == "httpx2"` 也写进了元数据。若对 requirements 做子串
        匹配，2.x 环境会误判成需要 httpx2——而那里根本没装，直接
        ModuleNotFoundError。CI 与开发机版本不同时这条最容易踩中。
        """
        import importlib.metadata as metadata

        core = [r for r in (metadata.requires("openai") or []) if "extra ==" not in r]
        uses_httpx2 = any(r.split(";")[0].strip().startswith("httpx2") for r in core)

        chosen = agent_mod._http_module()
        self.assertEqual(chosen.__name__, "httpx2" if uses_httpx2 else "httpx")
        # 选出来的模块必须真的能构造客户端，光名字对不算数
        self.assertTrue(callable(getattr(chosen, "Client", None)))


class CancelTest(unittest.TestCase):
    """取消：在最近的边界退出，且不留下残缺的历史。"""

    def _run(self, rounds, cancel):
        client = _client(rounds)
        with patch.object(agent_mod, "OpenAI", client):
            return list(agent_mod.run_agent(
                [{"role": "user", "content": "hi"}], CFG, cancel=cancel))

    def test_cancel_before_start_emits_cancelled(self):
        cancel = threading.Event()
        cancel.set()
        events = self._run([[_Chunk(_Delta(content="不该出现"))]], cancel)
        self.assertEqual(events, [{"type": "cancelled", "content": ""}])

    def test_cancel_mid_stream_keeps_partial_text(self):
        """分片之间发现取消：带上已生成的半截回答退出。"""
        cancel = threading.Event()

        class Stream:
            def __iter__(self):
                yield _Chunk(_Delta(content="前半句"))
                cancel.set()
                yield _Chunk(_Delta(content="不该出现"))

        class Client:
            def __init__(self, *a, **k):
                completions = type("Completions", (), {"create": staticmethod(lambda **kw: Stream())})
                self.chat = type("Chat", (), {"completions": completions()})()

        with patch.object(agent_mod, "OpenAI", Client):
            events = list(agent_mod.run_agent(
                [{"role": "user", "content": "hi"}], CFG, cancel=cancel))
        self.assertEqual([e["type"] for e in events], ["checkpoint", "text_delta", "cancelled"])
        self.assertEqual(events[-1]["content"], "前半句")

    def test_interrupt_closes_the_blocked_stream(self):
        """interrupt() 要关掉底层 HTTP 响应：模型沉默时工作线程卡在 socket read 上，
        只置标记得等它自己醒来，关掉响应才能立刻打断。"""
        token = agent_mod.CancelToken()
        closed = []

        class Response:
            def close(self):
                closed.append("response")

        class Stream:
            response = Response()

            def __iter__(self):
                yield _Chunk(_Delta(content="开头"))
                token.wait(timeout=5)  # 模拟沉默：一直阻塞到被取消
                yield _Chunk(_Delta(content="不该出现"))

            def close(self):
                closed.append("stream")

        class Client:
            def __init__(self, *a, **k):
                completions = type("Completions", (), {"create": staticmethod(lambda **kw: Stream())})
                self.chat = type("Chat", (), {"completions": completions()})()

        def consume():
            with patch.object(agent_mod, "OpenAI", Client):
                return list(agent_mod.run_agent(
                    [{"role": "user", "content": "hi"}], CFG, cancel=token))

        import threading as _t
        result = {}
        thread = _t.Thread(target=lambda: result.update(events=consume()))
        thread.start()
        token.wait(timeout=5) is None  # 等工作线程登记好流
        deadline = time.time() + 5
        while time.time() < deadline and token._active is None:
            time.sleep(0.01)
        token.interrupt()
        thread.join(timeout=5)

        self.assertFalse(thread.is_alive(), "interrupt 之后工作线程必须退出")
        self.assertIn("response", closed, "必须关掉底层响应（那才是卡住 read 的东西）")
        self.assertEqual([e["type"] for e in result["events"]], ["checkpoint", "text_delta", "cancelled"])
        self.assertEqual(result["events"][-1]["content"], "开头")

    def test_register_after_cancel_closes_stream_immediately(self):
        """登记前就已经被取消：流一建出来就关掉，不再去读。"""
        token = agent_mod.CancelToken()
        token.set()
        closed = []
        token._register(type("S", (), {"close": lambda self: closed.append(1)})())
        self.assertEqual(closed, [1])

    def test_cancel_during_backoff_wakes_immediately(self):
        cancel = threading.Event()
        waited = []

        def fake_wait(timeout):
            waited.append(timeout)
            cancel.set()
            return True

        cancel.wait = fake_wait
        client, state = RetryTest()._client([_HttpError(503)])
        with patch.object(agent_mod, "OpenAI", client):
            events = list(agent_mod.run_agent(
                [{"role": "user", "content": "hi"}], CFG, cancel=cancel))
        self.assertEqual([e["type"] for e in events], ["checkpoint", "retry", "cancelled"])
        self.assertEqual(len(state["kwargs"]), 1, "等待被取消打断，不该真的重试")
        self.assertTrue(waited, "要经过 Event.wait 才能被立刻唤醒")

    def test_cancel_between_tools_fills_tool_results(self):
        """取消时没执行的工具要补占位结果，否则下一轮请求会被接口拒绝（400）。"""
        cancel = threading.Event()

        def first_tool(*args, **kwargs):
            cancel.set()  # 第一个工具跑完时用户点了停止
            return "42"

        rounds = [
            [_Chunk(_Delta(tool_calls=[
                _ToolCall(0, "c1", "calculate", '{"expression":"1+1"}'),
                _ToolCall(1, "c2", "calculate", '{"expression":"2+2"}'),
            ]))],
            [_Chunk(_Delta(content="不该出现"))],
        ]
        with patch.object(agent_mod, "execute_tool", first_tool):
            events = self._run(rounds, cancel)
        types = [e["type"] for e in events]
        self.assertEqual(types[-1], "cancelled")
        self.assertEqual(types.count("tool_start"), 1, "第二个工具不该执行")

        # 历史：assistant(tool_calls x2) 后面必须正好跟两条 tool 消息
        messages = [e["message"] for e in events if e["type"] == "message"]
        assistant = next(m for m in messages if m["role"] == "assistant")
        tool_msgs = [m for m in messages if m["role"] == "tool"]
        self.assertEqual(len(assistant["tool_calls"]), 2)
        self.assertEqual(len(tool_msgs), 2)
        self.assertEqual({m["tool_call_id"] for m in tool_msgs},
                         {tc["id"] for tc in assistant["tool_calls"]})
        self.assertEqual(tool_msgs[0]["content"], "42")
        self.assertIn("未执行", tool_msgs[1]["content"])


if __name__ == "__main__":
    unittest.main()
