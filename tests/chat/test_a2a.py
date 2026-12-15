"""A2A（Agent2Agent）服务端测试，针对 **协议 v1.0**。

分两层：
- 协议层 / 任务执行器：纯 Python，不经过 HTTP（本文件）
- HTTP 端点行为：见 tests/chat/test_a2a_fastapi.py 与 test_runs.py 的
  A2AContinuationTest（原 TransactionTestCase 的 HTTP 用例已由它们替代）
"""
import unittest
from unittest.mock import patch

import agent_engine.a2a.protocol as proto
import agent_engine.graph.react as agent_mod
from agent_engine.a2a.server import TaskRunner, TaskStore


# ---------------------------------------------------------------------------
# 假模型：可控地产生「先调工具、再回答」两轮
# ---------------------------------------------------------------------------

class _Delta:
    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


class _Chunk:
    def __init__(self, delta):
        self.choices = [type("Choice", (), {"delta": delta})()]


class _ToolCall:
    def __init__(self, index, call_id, name, arguments):
        self.index = index
        self.id = call_id
        self.function = type("Fn", (), {"name": name, "arguments": arguments})()


def fake_openai(rounds):
    """返回一个可 patch 到 agent_engine.graph.react.OpenAI 的假客户端。"""
    state = {"i": 0}

    class _Completions:
        def create(self, **kwargs):
            round_data = rounds[min(state["i"], len(rounds) - 1)]
            state["i"] += 1
            return iter(round_data)

    class _Client:
        def __init__(self, *args, **kwargs):
            self.chat = type("Chat", (), {"completions": _Completions()})()

    return _Client


TOOL_THEN_ANSWER = [
    [_Chunk(_Delta(tool_calls=[_ToolCall(0, "call_1", "calculate", '{"expression": "(3+5)*7"}')]))],
    [_Chunk(_Delta(content="结果是 56"))],
]

FAKE_LLM_CONFIG = {"base_url": "http://fake.local/v1", "api_key": "test-key", "model": "fake-model"}


def _user_msg(text, context_id=None, message_id="m1"):
    return proto.user_message(text, context_id=context_id, message_id=message_id)


# ---------------------------------------------------------------------------
# 协议层
# ---------------------------------------------------------------------------

class ProtocolTest(unittest.TestCase):
    def test_protocol_version_is_1_0(self):
        self.assertEqual(proto.PROTOCOL_VERSION, "1.0")
        self.assertEqual(proto.PROTOCOL_MAJOR_MINOR, "1.0")

    def test_text_part_has_no_kind(self):
        """v1.0 删掉了 kind：老客户端靠 kind 判别会直接失效。"""
        part = proto.text_part("hi")
        self.assertEqual(part, {"text": "hi"})
        self.assertNotIn("kind", part)

    def test_extract_text(self):
        self.assertEqual(proto.extract_text({"parts": [proto.text_part("你好")]}), "你好")

    def test_extract_joins_multiple_parts(self):
        message = {"parts": [proto.text_part("第一段"), proto.text_part("第二段")]}
        self.assertEqual(proto.extract_text(message), "第一段\n第二段")

    def test_extract_data_part(self):
        """v1.0 的 DataPart 只有 data 成员，没有 kind。"""
        message = {"parts": [{"data": {"q": 1}}]}
        self.assertIn('"q": 1', proto.extract_text(message))

    def test_extract_file_part_is_flagged_not_silently_dropped(self):
        message = {"parts": [{"raw": "AAA", "filename": "a.png", "mediaType": "image/png"}]}
        self.assertIn("未处理的文件", proto.extract_text(message))
        self.assertTrue(proto.has_non_text_parts(message))

    def test_extract_ignores_empty(self):
        self.assertEqual(proto.extract_text({"parts": []}), "")

    def test_agent_message_shape(self):
        msg = proto.agent_message("hi", task_id="t1", context_id="c1")
        self.assertEqual(msg["role"], proto.ROLE_AGENT)
        self.assertEqual(msg["role"], "ROLE_AGENT")
        self.assertEqual(msg["taskId"], "t1")
        self.assertEqual(msg["contextId"], "c1")
        self.assertTrue(msg["messageId"].startswith("msg-"))
        self.assertNotIn("kind", msg)

    def test_user_message_shape(self):
        msg = proto.user_message("hi", context_id="c1")
        self.assertEqual(msg["role"], "ROLE_USER")
        self.assertEqual(msg["contextId"], "c1")
        self.assertNotIn("taskId", msg)

    def test_method_names_are_pascal_case(self):
        for name in ("SendMessage", "SendStreamingMessage", "GetTask",
                     "ListTasks", "CancelTask", "SubscribeToTask"):
            self.assertIn(name, proto.METHOD_ALIASES)
        # 0.x 的斜杠方法名不再是合法方法名
        self.assertNotIn("message/send", proto.METHOD_ALIASES)
        self.assertEqual(proto.LEGACY_METHODS["message/send"], "SendMessage")

    def test_task_dict_shape(self):
        task = proto.A2ATask(task_id="t1", context_id="c1")
        data = task.to_dict()
        for key in ("id", "contextId", "status", "artifacts", "history"):
            self.assertIn(key, data)
        self.assertEqual(data["status"]["state"], "TASK_STATE_SUBMITTED")
        self.assertNotIn("kind", data)
        self.assertNotIn("protocolVersion", data)

    def test_timestamp_has_milliseconds(self):
        """v1.0 要求毫秒精度。"""
        ts = proto.now_iso()
        self.assertRegex(ts, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")

    def test_history_length_limits(self):
        task = proto.A2ATask(task_id="t1", context_id="c1")
        task.history = [proto.agent_message(f"m{i}", task_id="t1", context_id="c1") for i in range(5)]
        self.assertEqual(len(task.to_dict(history_length=2)["history"]), 2)
        self.assertEqual(len(task.to_dict()["history"]), 5)

    def test_history_length_zero_omits_field(self):
        """v1.0 §3.2.4：0 表示不要 history，字段应省略。"""
        task = proto.A2ATask(task_id="t1", context_id="c1")
        task.history = [proto.agent_message("m", task_id="t1", context_id="c1")]
        self.assertNotIn("history", task.to_dict(history_length=0))

    def test_stream_events_use_stream_response_wrapper(self):
        """v1.0：StreamResponse 是 oneof {task, message, statusUpdate, artifactUpdate}。"""
        task = proto.A2ATask(task_id="t1", context_id="c1")

        task_event = proto.stream_task(task)
        self.assertIn("task", task_event)
        self.assertNotIn("kind", task_event)

        status_event = proto.stream_status(task)
        self.assertIn("statusUpdate", status_event)
        self.assertNotIn("kind", status_event)
        self.assertNotIn("final", status_event["statusUpdate"])

        art = proto.artifact_from_text("答案")
        art_event = proto.stream_artifact(task, art)
        self.assertIn("artifactUpdate", art_event)
        self.assertNotIn("kind", art_event)
        self.assertNotIn("final", art_event["artifactUpdate"])

        msg_event = proto.stream_message(proto.agent_message("x", task_id="t1", context_id="c1"))
        self.assertIn("message", msg_event)

    def test_is_terminal_status_event(self):
        task = proto.A2ATask(task_id="t1", context_id="c1")
        task.set_state(proto.WORKING)
        self.assertFalse(proto.is_terminal_status_event(proto.stream_status(task)))
        task.set_state(proto.COMPLETED)
        self.assertTrue(proto.is_terminal_status_event(proto.stream_status(task)))

    def test_error_data_has_type_discriminator(self):
        """v1.0：error.data 是数组，每项必须带 @type。"""
        info = proto.error_info("TASK_NOT_FOUND", metadata={"taskId": "x"})
        self.assertEqual(info["@type"], "type.googleapis.com/google.rpc.ErrorInfo")
        self.assertEqual(info["reason"], "TASK_NOT_FOUND")
        br = proto.bad_request([{"field": "f", "description": "d"}])
        self.assertEqual(br["@type"], "type.googleapis.com/google.rpc.BadRequest")

    def test_a2a_error_codes_match_v1_table(self):
        """v1.0 §5.4 的 JSON-RPC 映射表。"""
        expected = {
            "ERROR_TASK_NOT_FOUND": -32001,
            "ERROR_TASK_NOT_CANCELABLE": -32002,
            "ERROR_PUSH_NOT_SUPPORTED": -32003,
            "ERROR_UNSUPPORTED_OPERATION": -32004,
            "ERROR_CONTENT_TYPE_NOT_SUPPORTED": -32005,
            "ERROR_INVALID_AGENT_RESPONSE": -32006,
            "ERROR_EXTENDED_CARD_NOT_CONFIGURED": -32007,
            "ERROR_EXTENSION_SUPPORT_REQUIRED": -32008,
            "ERROR_VERSION_NOT_SUPPORTED": -32009,
        }
        for name, code in expected.items():
            self.assertEqual(getattr(proto, name), code, name)


class AgentCardTest(unittest.TestCase):
    def test_card_uses_supported_interfaces(self):
        """v1.0：协议版本与 url 都下沉到 supportedInterfaces。"""
        card = proto.build_agent_card("http://127.0.0.1:8000/", "deepseek",
                                      ["calculate", "sqlite__query"])
        for key in ("name", "description", "version", "capabilities",
                    "defaultInputModes", "defaultOutputModes", "skills",
                    "supportedInterfaces"):
            self.assertIn(key, card)

        # 这些字段在 v1.0 已不存在于顶层
        self.assertNotIn("protocolVersion", card)
        self.assertNotIn("url", card)
        self.assertNotIn("preferredTransport", card)
        self.assertNotIn("supportsAuthenticatedExtendedCard", card)

        iface = card["supportedInterfaces"][0]
        self.assertEqual(iface["protocolBinding"], "JSONRPC")
        self.assertEqual(iface["protocolVersion"], "1.0")
        self.assertTrue(iface["url"].endswith("/a2a"))

    def test_card_capabilities_v1_shape(self):
        card = proto.build_agent_card("http://x/", "", ["calculate"])
        self.assertTrue(card["capabilities"]["streaming"])
        self.assertFalse(card["capabilities"]["pushNotifications"])
        self.assertIn("extendedAgentCard", card["capabilities"])
        # stateTransitionHistory 在 v1.0 已移除
        self.assertNotIn("stateTransitionHistory", card["capabilities"])

    def test_card_has_documentation_url(self):
        card = proto.build_agent_card("http://x/", "", ["calculate"],
                                      documentation_url="http://x/a2a/guide")
        self.assertEqual(card["documentationUrl"], "http://x/a2a/guide")

    def test_skills_inferred_from_tools(self):
        card = proto.build_agent_card("http://x/", "", ["calculate", "sqlite__query"])
        skill_ids = {s["id"] for s in card["skills"]}
        self.assertIn("agentic-loop", skill_ids)
        self.assertIn("sqlite-query", skill_ids)

    def test_card_omits_sqlite_skill_without_tools(self):
        card = proto.build_agent_card("http://x/", "", ["calculate"])
        self.assertNotIn("sqlite-query", {s["id"] for s in card["skills"]})

    def test_connection_guide_is_self_consistent(self):
        """指南里写的版本必须和协议层一致，否则文档会骗人。"""
        guide = proto.build_connection_guide("http://127.0.0.1:8000/")
        self.assertEqual(guide["protocolVersion"], proto.PROTOCOL_VERSION)
        self.assertEqual(guide["requiredHeaders"]["A2A-Version"], proto.PROTOCOL_MAJOR_MINOR)
        self.assertEqual(guide["endpoints"]["agentCard"], "http://127.0.0.1:8000/agent-card.json")
        methods = {m["method"] for m in guide["methods"]}
        self.assertTrue({"SendMessage", "SendStreamingMessage", "GetTask",
                         "ListTasks", "CancelTask"} <= methods)
        self.assertIn("curl", guide["quickstart"])


# ---------------------------------------------------------------------------
# 任务执行器
# ---------------------------------------------------------------------------

class TaskRunnerTest(unittest.TestCase):
    def setUp(self):
        self.store = TaskStore()

    def _task(self, text="算一下"):
        return self.store.create("ctx-1", _user_msg(text))

    def test_completes_and_produces_artifact(self):
        task = self._task()
        runner = TaskRunner(self.store, llm_config=FAKE_LLM_CONFIG)
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            runner.start(task, "算一下", [])
            runner.wait(task, timeout=30)

        self.assertEqual(task.state, proto.COMPLETED)
        self.assertTrue(task.terminal)
        self.assertEqual(task.artifacts[0]["parts"][0]["text"], "结果是 56")
        texts = [h["parts"][0]["text"] for h in task.history]
        self.assertTrue(any("调用工具 calculate" in t for t in texts))
        self.assertTrue(any("工具返回：56" in t for t in texts))

    def test_llm_error_marks_task_failed(self):
        task = self._task()

        def boom(**kwargs):
            raise RuntimeError("429 quota exceeded")

        class _Client:
            def __init__(self, *a, **k):
                self.chat = type("C", (), {"completions": type("D", (), {"create": staticmethod(boom)})()})()

        runner = TaskRunner(self.store, llm_config=FAKE_LLM_CONFIG)
        with patch.object(agent_mod, "OpenAI", _Client):
            runner.start(task, "算一下", [])
            runner.wait(task, timeout=30)

        self.assertEqual(task.state, proto.FAILED)
        self.assertIn("429", task.error)
        # 失败原因必须出现在 history 里，客户端才看得到
        texts = [h["parts"][0]["text"] for h in task.history]
        self.assertTrue(any("429" in t for t in texts))

    def test_cancel_is_honored(self):
        task = self._task()
        slow_rounds = [[_Chunk(_Delta(content="思考中…"))]] * 50
        runner = TaskRunner(self.store, llm_config=FAKE_LLM_CONFIG)
        with patch.object(agent_mod, "OpenAI", fake_openai(slow_rounds)):
            task.cancel_requested = True  # 立刻取消
            runner.start(task, "算一下", [])
            runner.wait(task, timeout=30)

        self.assertEqual(task.state, proto.CANCELED)

    def test_store_lists_and_filters_by_context(self):
        t1 = self._task()
        t2 = self.store.create("ctx-2", _user_msg("x", context_id="ctx-2", message_id="m2"))
        self.assertEqual(len(self.store.list()), 2)
        self.assertEqual(len(self.store.list("ctx-1")), 1)
        self.assertEqual(self.store.list("ctx-1")[0].task_id, t1.task_id)
        self.assertIsNotNone(self.store.get(t2.task_id))

    def test_store_caps_size(self):
        store = TaskStore(max_tasks=3)
        for i in range(6):
            store.create(f"c{i}", _user_msg("x", message_id=f"m{i}"))
        self.assertLessEqual(len(store.list()), 3)
