"""A2A（Agent2Agent）服务端测试，针对 **协议 v1.0**。

分两层：
1. 协议层与任务状态机（不联网、不调 LLM，用假模型驱动 run_agent）
2. HTTP 层（agent-card 发现、JSON-RPC 方法、错误码、会话复用、流式）

为什么不用真模型：CI 里没有 API Key，且 LLM 输出不确定；
这里验证的是「协议与状态机是否正确」，不是「模型答得对不对」。

v1.0 的破坏性变更在本文件里都有对应断言，防止回退：
- 无 `kind` 判别字段（Part 与流事件都是成员名即类型）
- 枚举是 TASK_STATE_* / ROLE_*
- 流事件无 `final`
- AgentCard 用 supportedInterfaces，顶层无 protocolVersion/url
- 方法名 PascalCase
"""
import json
import unittest
from unittest.mock import patch

from django.test import TestCase, TransactionTestCase

import agent_engine.a2a.protocol as proto
import agent_engine.graph.react as agent_mod
from agent_engine.a2a.server import TaskRunner, TaskStore
from chat.models import ChatMessage, ChatSession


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


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------

class A2AHttpTest(TransactionTestCase):
    """/agent-card.json、/a2a/guide 与 /a2a 的 HTTP 行为。

    用 TransactionTestCase 而不是 TestCase：A2A 的执行在**后台线程**里，
    而 TestCase 把每个用例包在一个未提交的事务里，后台线程用的是另一条连接，
    看不到这些数据，也写不进去（表现为 "database table is locked" 与查不到记录）。
    """

    def setUp(self):
        # A2A 的模型配置来自数据库；测试环境没有 .env，必须显式给一份，
        # 否则任务会在"未配置 API_KEY"处失败，掩盖真正要验证的东西。
        from chat import a2a_views

        self._patcher = patch.object(a2a_views, "_llm_config", return_value=FAKE_LLM_CONFIG)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

        # runner 按会话缓存并按需构造，清空以免复用带了旧配置的实例
        a2a_views._RUNNERS.clear()
        self.addCleanup(a2a_views._RUNNERS.clear)
        self.addCleanup(a2a_views.STORE.clear)
        # 有的用例（returnImmediately）故意不等任务结束就返回，后台线程还会写库。
        # 测试库 flush 前必须把这些线程收干净，否则偶发 "database table is locked"。
        self.addCleanup(self._join_runners)

    @staticmethod
    def _join_runners():
        from chat import a2a_views

        for runner in list(a2a_views._RUNNERS.values()):
            runner.join_all(timeout=30.0)

    def _rpc(self, method, params=None, request_id=1, version="1.0"):
        headers = {}
        if version is not None:
            headers["HTTP_A2A_VERSION"] = version
        return self.client.post(
            "/a2a",
            data=json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method,
                             "params": params or {}}),
            content_type="application/json",
            **headers,
        )

    # ---------- 发现 ----------

    def test_agent_card_endpoint(self):
        resp = self.client.get("/agent-card.json")
        self.assertEqual(resp.status_code, 200)
        card = resp.json()
        self.assertEqual(card["supportedInterfaces"][0]["protocolVersion"],
                         proto.PROTOCOL_MAJOR_MINOR)
        self.assertTrue(card["capabilities"]["streaming"])
        self.assertTrue(card["skills"])
        # 卡片要告诉客户端去哪读"怎么连我"
        self.assertTrue(card["documentationUrl"].endswith("/a2a/guide"))

    def test_connection_guide_endpoint(self):
        resp = self.client.get("/a2a/guide")
        self.assertEqual(resp.status_code, 200)
        guide = resp.json()
        self.assertEqual(guide["protocolVersion"], proto.PROTOCOL_VERSION)
        self.assertEqual(guide["transport"]["binding"], "JSONRPC")
        self.assertEqual(guide["requiredHeaders"]["A2A-Version"], proto.PROTOCOL_MAJOR_MINOR)
        self.assertIn("SendMessage", {m["method"] for m in guide["methods"]})

    def test_agent_card_infers_mcp_skills_from_configured_services(self):
        """卡片要能反映"配了哪些 MCP 服务"。

        这里曾是 bug：传进去的是 `服务名__x` 这种占位工具名，
        而技能推导按真实工具名匹配（__query / list_files），所以永远匹配不上，
        卡片只剩一条通用技能——外部 agent 因此看不到 sqlite 与文件能力。
        """
        from chat.models import MCPServerConfig

        MCPServerConfig.objects.create(
            name="sqlite", transport="stdio", command="x",
            args=["-m", "agent_engine.mcp.servers.sqlite"],
            env={"MCP_SQLITE_DB": "/tmp/x.db"}, enabled=True)
        MCPServerConfig.objects.create(
            name="filesystem", transport="stdio", command="x",
            args=["-m", "agent_engine.mcp.servers.fs"], enabled=True)

        card = self.client.get("/agent-card.json").json()
        skill_ids = {s["id"] for s in card["skills"]}
        self.assertIn("sqlite-query", skill_ids)
        self.assertIn("filesystem", skill_ids)

    def test_well_known_redirects(self):
        resp = self.client.get("/.well-known/agent-card.json")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/agent-card.json", resp["Location"])

    # ---------- 端点与错误 ----------

    def test_get_on_endpoint_is_405(self):
        resp = self.client.get("/a2a")
        self.assertEqual(resp.status_code, 405)
        self.assertIn("POST", resp.json()["error"])

    def test_unknown_method_is_rpc_error(self):
        resp = self._rpc("tasks/nope")
        self.assertEqual(resp.json()["error"]["code"], proto.ERROR_METHOD_NOT_FOUND)

    def test_legacy_method_name_gets_migration_hint(self):
        """0.x 客户端用 message/send 时，要告诉它改名了，而不是只说"不支持"。"""
        body = self._rpc("message/send",
                         {"message": _user_msg("算")}).json()
        self.assertEqual(body["error"]["code"], proto.ERROR_METHOD_NOT_FOUND)
        self.assertIn("SendMessage", body["error"]["message"])
        self.assertEqual(body["error"]["data"][0]["reason"], "METHOD_RENAMED")
        self.assertEqual(body["error"]["data"][0]["metadata"]["useInstead"], "SendMessage")

    def test_empty_message_is_invalid_params(self):
        resp = self._rpc("SendMessage", {"message": {"role": "ROLE_USER", "parts": []}})
        body = resp.json()
        self.assertEqual(body["error"]["code"], proto.ERROR_INVALID_PARAMS)
        # v1.0：结构化错误详情
        self.assertEqual(body["error"]["data"][0]["@type"],
                         "type.googleapis.com/google.rpc.BadRequest")

    def test_bad_json_is_parse_error(self):
        resp = self.client.post("/a2a", data="{not json", content_type="application/json")
        self.assertEqual(resp.json()["error"]["code"], proto.ERROR_PARSE)

    def test_unsupported_version_is_version_error(self):
        body = self._rpc("GetTask", {"id": "x"}, version="2.0").json()
        self.assertEqual(body["error"]["code"], proto.ERROR_VERSION_NOT_SUPPORTED)

    def test_missing_version_header_is_tolerated(self):
        """缺头放行（宽松），但不能因此报错——有些最小客户端不会带。"""
        resp = self._rpc("GetTask", {"id": "nope"}, version=None)
        self.assertEqual(resp.json()["error"]["code"], proto.ERROR_TASK_NOT_FOUND)

    def test_task_get_missing_is_error(self):
        resp = self._rpc("GetTask", {"id": "nope"})
        self.assertEqual(resp.json()["error"]["code"], proto.ERROR_TASK_NOT_FOUND)

    def test_cancel_unknown_task_is_error(self):
        resp = self._rpc("CancelTask", {"id": "nope"})
        self.assertEqual(resp.json()["error"]["code"], proto.ERROR_TASK_NOT_FOUND)

    def test_subscribe_to_task_is_unsupported(self):
        body = self._rpc("SubscribeToTask", {"id": "x"}).json()
        self.assertEqual(body["error"]["code"], proto.ERROR_UNSUPPORTED_OPERATION)

    def test_push_notification_methods_are_absent(self):
        """未实现的方法要明确报错，不能静默成功，也不能退化成 -32601。

        v1.0 §3.3.4 Capability Validation：卡片声明 pushNotifications=false 时，
        推送配置的四个方法 MUST 返回 PushNotificationNotSupportedError(-32003)。
        报 -32601「方法不存在」是错的：方法存在，只是这个 agent 不支持。
        """
        for method in ("CreateTaskPushNotificationConfig",
                       "GetTaskPushNotificationConfig",
                       "ListTaskPushNotificationConfigs",
                       "DeleteTaskPushNotificationConfig"):
            body = self._rpc(method, {}).json()
            self.assertEqual(body["error"]["code"], proto.ERROR_PUSH_NOT_SUPPORTED, method)
            self.assertEqual(body["error"]["data"][0]["reason"],
                             "PUSH_NOTIFICATION_NOT_SUPPORTED")

    def test_unknown_method_stays_method_not_found(self):
        """确实不存在的方法仍然是 -32601，别和上面的能力错误混为一谈。"""
        body = self._rpc("NoSuchMethod", {}).json()
        self.assertEqual(body["error"]["code"], proto.ERROR_METHOD_NOT_FOUND)

    def test_extended_card_without_capability_is_unsupported(self):
        """extendedAgentCard=false → -32004；-32007 只用于「声明支持但没配」。"""
        body = self._rpc("GetExtendedAgentCard", {}).json()
        self.assertEqual(body["error"]["code"], proto.ERROR_UNSUPPORTED_OPERATION)

    # ---------- 主流程 ----------

    def test_message_send_completes_and_reuses_session(self):
        """contextId 应当映射成一个 ChatSession，对话要落库。"""
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            resp = self._rpc("SendMessage", {
                "message": _user_msg("算 (3+5)*7", context_id="ctx-demo"),
            })
        body = resp.json()
        self.assertIn("result", body)
        task = body["result"]["task"]
        self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(task["artifacts"][0]["parts"][0]["text"], "结果是 56")
        self.assertNotIn("kind", task)

        # 会话复用：A2A 的对话能在页面上看到
        session = ChatSession.objects.get(session_id="ctx-demo")
        self.assertTrue(session.title)
        roles = list(ChatMessage.objects.filter(session_id="ctx-demo").values_list("role", flat=True))
        self.assertIn("user", roles)
        self.assertIn("assistant", roles)

    def test_send_message_response_is_task_wrapper(self):
        """v1.0：SendMessageResponse 是 oneof {task, message}。"""
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            body = self._rpc("SendMessage", {
                "message": _user_msg("算", context_id="ctx-wrap"),
            }).json()
        self.assertIn("task", body["result"])
        self.assertIn("id", body["result"]["task"])

    def test_return_immediately(self):
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            body = self._rpc("SendMessage", {
                "message": _user_msg("算", context_id="ctx-imm"),
                "configuration": {"returnImmediately": True},
            }).json()
            task_id = body["result"]["task"]["id"]
            # 立即返回时任务还没跑完
            self.assertIn(body["result"]["task"]["status"]["state"],
                          {"TASK_STATE_SUBMITTED", "TASK_STATE_WORKING", "TASK_STATE_COMPLETED"})

            # 后台线程必须仍在**假模型**的作用域里跑完：
            # patch 一退出，它就会去 new 真的 OpenAI 客户端连 fake.local，
            # 白等十几秒 DNS 超时，还可能撞上测试库 flush 拿到 table is locked。
            self._join_runners()

        done = self._rpc("GetTask", {"id": task_id}).json()["result"]
        self.assertEqual(done["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(done["artifacts"][0]["parts"][0]["text"], "结果是 56")

    def test_get_task_after_send(self):
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            created = self._rpc("SendMessage", {
                "message": _user_msg("算", context_id="ctx-get"),
            }).json()["result"]["task"]

        body = self._rpc("GetTask", {"id": created["id"]}).json()
        self.assertEqual(body["result"]["status"]["state"], "TASK_STATE_COMPLETED")

    def test_list_tasks_filters_and_paginates(self):
        """v1.0 的 ListTasks：{tasks, nextPageToken, pageSize, totalSize}，游标分页。"""
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            self._rpc("SendMessage", {"message": _user_msg("a", context_id="ctx-a")})
            self._rpc("SendMessage", {"message": _user_msg("b", context_id="ctx-b")})

        body = self._rpc("ListTasks", {"contextId": "ctx-a"}).json()["result"]
        self.assertEqual(body["totalSize"], 1)
        self.assertEqual(len(body["tasks"]), 1)
        self.assertEqual(body["nextPageToken"], "")
        self.assertEqual(body["pageSize"], 50)

        all_body = self._rpc("ListTasks", {"pageSize": 1}).json()["result"]
        self.assertEqual(len(all_body["tasks"]), 1)
        self.assertEqual(all_body["totalSize"], 2)
        self.assertTrue(all_body["nextPageToken"])

        next_page = self._rpc("ListTasks", {
            "pageSize": 1, "pageToken": all_body["nextPageToken"]}).json()["result"]
        self.assertEqual(len(next_page["tasks"]), 1)
        self.assertEqual(next_page["nextPageToken"], "")

    def test_list_tasks_filters_by_status(self):
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            self._rpc("SendMessage", {"message": _user_msg("a", context_id="ctx-s")})
        body = self._rpc("ListTasks", {"status": "TASK_STATE_WORKING"}).json()["result"]
        self.assertEqual(body["totalSize"], 0)
        body = self._rpc("ListTasks", {"status": "TASK_STATE_COMPLETED"}).json()["result"]
        self.assertEqual(body["totalSize"], 1)

    def test_bad_page_token_is_invalid_params(self):
        body = self._rpc("ListTasks", {"pageToken": "abc"}).json()
        self.assertEqual(body["error"]["code"], proto.ERROR_INVALID_PARAMS)

    def test_bad_status_filter_is_invalid_params(self):
        """status 不是 TaskState 枚举值时要报错，而不是静默返回空列表。"""
        body = self._rpc("ListTasks", {"status": "TASK_STATE_RUNNING"}).json()
        self.assertEqual(body["error"]["code"], proto.ERROR_INVALID_PARAMS)
        self.assertEqual(body["error"]["data"][0]["fieldViolations"][0]["field"], "status")

    def test_list_tasks_omits_artifacts_by_default(self):
        """v1.0 §3.1.4：includeArtifacts 默认 false，artifacts 字段必须整体省略。

        注意是「省略」而不是「给空数组」——规范专门写了这句，
        客户端会用字段存在性区分"没要"和"没有"。
        """
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            self._rpc("SendMessage", {"message": _user_msg("算", context_id="ctx-inc")})

        default = self._rpc("ListTasks", {"contextId": "ctx-inc"}).json()["result"]["tasks"][0]
        self.assertNotIn("artifacts", default)

        with_art = self._rpc("ListTasks", {
            "contextId": "ctx-inc", "includeArtifacts": True}).json()["result"]["tasks"][0]
        self.assertIn("artifacts", with_art)
        self.assertEqual(with_art["artifacts"][0]["parts"][0]["text"], "结果是 56")

    # ---------- 参数校验（这些早年都是 500） ----------

    def test_non_object_body_is_invalid_request(self):
        for payload in ('null', '[{"jsonrpc": "2.0", "id": 1, "method": "GetTask"}]'):
            resp = self.client.post("/a2a", data=payload, content_type="application/json")
            self.assertEqual(resp.status_code, 200, payload)
            self.assertEqual(resp.json()["error"]["code"], proto.ERROR_INVALID_REQUEST, payload)

    def test_non_object_params_is_invalid_params(self):
        body = self._rpc("GetTask", [1, 2]).json()
        self.assertEqual(body["error"]["code"], proto.ERROR_INVALID_PARAMS)

    def test_missing_method_is_invalid_request(self):
        resp = self.client.post("/a2a", data=json.dumps({"jsonrpc": "2.0", "id": 1}),
                                content_type="application/json")
        self.assertEqual(resp.json()["error"]["code"], proto.ERROR_INVALID_REQUEST)

    def test_bad_history_length_is_invalid_params_not_500(self):
        """historyLength 是 optional int32：给字符串要报参数错，不能崩成 500。"""
        for method in ("GetTask", "ListTasks"):
            params = {"historyLength": "abc"}
            if method == "GetTask":
                params["id"] = "whatever"
            body = self._rpc(method, params).json()
            # GetTask 先查任务；任务不存在是 -32001，这里要的是"存在时参数校验"，
            # 所以只断言不是 500，也不该是内部错误
            self.assertNotEqual(body["error"]["code"], proto.ERROR_INTERNAL, method)
            self.assertIn(body["error"]["code"],
                          {proto.ERROR_INVALID_PARAMS, proto.ERROR_TASK_NOT_FOUND}, method)

    def test_version_error_echoes_request_id(self):
        """版本错误也要带回 id，否则客户端没法把响应和请求对上。"""
        body = self._rpc("GetTask", {"id": "x"}, request_id=777, version="2.0").json()
        self.assertEqual(body["error"]["code"], proto.ERROR_VERSION_NOT_SUPPORTED)
        self.assertEqual(body["id"], 777)

    def test_status_timestamp_is_stable_between_reads(self):
        """status.timestamp 是"状态最后一次变化"的时间，不是读取时间。

        早先每次 to_dict 都现取 now()，同一个任务连查两次时间戳都在往前跳，
        客户端据此判断"有没有更新"会一直误判，ListTasks 的排序也失去意义。
        """
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            task = self._rpc("SendMessage", {
                "message": _user_msg("算", context_id="ctx-ts"),
            }).json()["result"]["task"]

        first = self._rpc("GetTask", {"id": task["id"]}).json()["result"]["status"]["timestamp"]
        second = self._rpc("GetTask", {"id": task["id"]}).json()["result"]["status"]["timestamp"]
        self.assertEqual(first, second)

    # ---------- 多轮（taskId） ----------

    def test_send_with_task_id_is_rejected_with_hint(self):
        """本服务不支持任务内续写：带 taskId 必须明确报错，不能悄悄新建一个。

        悄悄新建是最坏的一种：客户端以为接上了上一轮，实际历史是空的。
        报错文案里给出替代做法（用 contextId 续聊）。
        """
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            first = self._rpc("SendMessage", {
                "message": _user_msg("算", context_id="ctx-turn"),
            }).json()["result"]["task"]

            follow = proto.user_message("再算一次", context_id="ctx-turn")
            follow["taskId"] = first["id"]
            body = self._rpc("SendMessage", {"message": follow}).json()

        self.assertEqual(body["error"]["code"], proto.ERROR_UNSUPPORTED_OPERATION)
        hint = body["error"]["data"][0]["metadata"]["hint"]
        self.assertIn("contextId", hint)

    def test_same_context_id_starts_a_new_task_with_history(self):
        """多轮的正规做法：复用 contextId。新任务，但历史带过去了。"""
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            first = self._rpc("SendMessage", {
                "message": _user_msg("算", context_id="ctx-round"),
            }).json()["result"]["task"]
            second = self._rpc("SendMessage", {
                "message": _user_msg("再算一次", context_id="ctx-round", message_id="m2"),
            }).json()["result"]["task"]

        self.assertNotEqual(second["id"], first["id"], "应当是一个新任务")
        self.assertEqual(second["contextId"], first["contextId"], "但 contextId 相同")

    def test_send_to_terminal_task_is_unsupported(self):
        """v1.0：终态任务不能再收消息，要报 -32004。"""
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            first = self._rpc("SendMessage", {
                "message": _user_msg("算", context_id="ctx-done"),
            }).json()["result"]["task"]

        follow = proto.user_message("再来", context_id="ctx-done")
        follow["taskId"] = first["id"]
        body = self._rpc("SendMessage", {"message": follow}).json()
        self.assertEqual(body["error"]["code"], proto.ERROR_UNSUPPORTED_OPERATION)

    def test_send_with_unknown_task_id_is_not_found(self):
        msg = proto.user_message("算")
        msg["taskId"] = "task-nope"
        body = self._rpc("SendMessage", {"message": msg}).json()
        self.assertEqual(body["error"]["code"], proto.ERROR_TASK_NOT_FOUND)

    def test_context_task_id_mismatch_is_invalid_params(self):
        """contextId 与 taskId 不一致必须拒绝，不能猜一个用。

        参数校验要**先于**状态判断：给了一组自相矛盾的参数，
        先报"参数不对"比先报"任务已结束"更有用。
        """
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            created = self._rpc("SendMessage", {
                "message": _user_msg("算", context_id="ctx-mismatch"),
            }).json()["result"]["task"]

        follow = proto.user_message("再来", context_id="ctx-other")
        follow["taskId"] = created["id"]
        body = self._rpc("SendMessage", {"message": follow}).json()
        self.assertEqual(body["error"]["code"], proto.ERROR_INVALID_PARAMS)

    # ---------- 流式 ----------

    def _stream(self, context_id, prompt="算"):
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            resp = self.client.post(
                "/a2a",
                data=json.dumps({"jsonrpc": "2.0", "id": 9, "method": "SendStreamingMessage",
                                 "params": {"message": _user_msg(prompt, context_id=context_id)}}),
                content_type="application/json",
                HTTP_A2A_VERSION="1.0",
            )
            self.assertEqual(resp["Content-Type"], "text/event-stream")
            chunks = [c.decode() if isinstance(c, bytes) else c for c in resp.streaming_content]
        raw = "".join(chunks)
        return [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ")]

    def test_stream_emits_wrapped_events(self):
        """v1.0：每条 SSE data 是完整 JSON-RPC 响应，result 是 StreamResponse。"""
        events = self._stream("ctx-stream")
        self.assertTrue(events)

        # 每条都必须是 JSON-RPC 信封
        for ev in events:
            self.assertEqual(ev["jsonrpc"], "2.0")
            self.assertEqual(ev["id"], 9)
            self.assertIn("result", ev)

        results = [e["result"] for e in events]
        self.assertTrue(any("task" in r for r in results))
        self.assertTrue(any("statusUpdate" in r for r in results))
        self.assertTrue(any("artifactUpdate" in r for r in results))

        # 流里**不该**出现裸 message 事件：官方 a2a-sdk 收到它就 return，
        # 把后面的 artifact 与终态一起丢掉（实测过）。过程信息走 status.message。
        self.assertFalse(any("message" in r for r in results),
                         "流式响应里不应有裸 message 事件，过程信息应挂在 status.message 上")

        # 过程消息必须能在 status.message 里看到
        progress = [r["statusUpdate"]["status"].get("message") for r in results
                    if "statusUpdate" in r]
        self.assertTrue(any(m and "调用工具" in json.dumps(m, ensure_ascii=False)
                            for m in progress),
                        "工具调用过程应出现在 status.message 里")

        # 没有 v0.x 的 kind / final
        for r in results:
            self.assertNotIn("kind", r)
            for key in ("statusUpdate", "artifactUpdate"):
                if key in r:
                    self.assertNotIn("final", r[key])

        # 最后一条终态必须是 completed
        terminal = [r for r in results
                    if proto.is_terminal_status_event(r)]
        self.assertTrue(terminal)
        self.assertEqual(terminal[-1]["statusUpdate"]["status"]["state"], "TASK_STATE_COMPLETED")

    def test_no_bare_message_event_in_stream(self):
        """流里绝不能出现裸 `message` 事件。

        官方 a2a-sdk 的 `_process_stream` 写着：
            if after_args.result.HasField('message'): return
        收到 message 就认为流结束——把后面的 artifact 与终态一起丢掉。
        这不是 SDK 的 bug：规范说 messages 不该用来交付产物，
        过程信息应挂在 status.message 上。这条测试锁住该行为。
        """
        events = self._stream("ctx-no-bare-msg")
        results = [e["result"] for e in events]
        self.assertFalse([r for r in results if "message" in r],
                         "出现了裸 message 事件，官方 SDK 会提前终止流")

    def test_artifact_is_the_only_output_channel(self):
        """答案只走 artifact，不再往 history 里复制一份同文消息。"""
        events = self._stream("ctx-art-only")
        results = [e["result"] for e in events]
        artifacts = [r["artifactUpdate"]["artifact"] for r in results if "artifactUpdate" in r]
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0]["parts"][0]["text"], "结果是 56")

    def test_stream_artifact_arrives_before_terminal_status(self):
        """artifact 必须排在终态 statusUpdate 之前。

        v1.0 没有 `final`，客户端收到终态就关流。若顺序反了，
        客户端能拿到 completed 却永远看不到答案——这是最容易踩的一脚。
        """
        events = self._stream("ctx-stream-order")
        results = [e["result"] for e in events]
        last_artifact = max(i for i, r in enumerate(results) if "artifactUpdate" in r)
        terminal = max(i for i, r in enumerate(results) if proto.is_terminal_status_event(r))
        self.assertLess(last_artifact, terminal,
                        "artifactUpdate 必须早于终态 statusUpdate")

    def test_stream_keeps_artifacts_for_get_task(self):
        """回归测试：流式推完 artifact 不能把它从任务上删掉。

        曾经在 SSE 循环里写 `task.artifacts = []` 来防重复推送，
        结果流式任务结束之后 GetTask 永远返回空 artifacts（数据丢失）。
        """
        events = self._stream("ctx-stream-art")
        results = [e["result"] for e in events]
        task_id = next(r["task"]["id"] for r in results if "task" in r)

        # 流里推过 artifact
        self.assertTrue(any("artifactUpdate" in r for r in results))

        # 流结束后任务上仍然拿得到（这才是真数据源）
        body = self._rpc("GetTask", {"id": task_id}).json()["result"]
        self.assertEqual(body["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertTrue(body["artifacts"], "流式任务结束后 artifacts 不该为空")
        self.assertEqual(body["artifacts"][0]["parts"][0]["text"], "结果是 56")

    def test_stream_artifact_not_sent_twice(self):
        """用游标防重复推送，但不许删数据。"""
        events = self._stream("ctx-stream-dup")
        results = [e["result"] for e in events]
        artifacts = [r["artifactUpdate"]["artifact"]["artifactId"]
                     for r in results if "artifactUpdate" in r]
        self.assertEqual(len(artifacts), len(set(artifacts)), "同一 artifact 不该推两次")


# ---------------------------------------------------------------------------
# 参考客户端
# 参考客户端：证明"外部"确实能连上，而不是服务端自证
# ---------------------------------------------------------------------------

class _FakeHttpResp:
    def __init__(self, raw: bytes):
        self._raw = raw

    def read(self):
        return self._raw

    def __iter__(self):
        # urllib 的流式读取按行迭代
        return iter(self._raw.splitlines(keepends=True))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ReferenceClientTest(TransactionTestCase):
    """用 agent_engine.a2a.client（只依赖标准库）真的跑一遍请求-响应。

    前面的用例走 Django test client，测的是"视图对不对"；
    这里测的是"一个照着 /a2a/guide 写的客户端能不能用"——两者会分叉：
    信封少一层、方法名写错、卡片字段位置变了，前者都发现不了。
    """

    def setUp(self):
        from chat import a2a_views

        self._patcher = patch.object(a2a_views, "_llm_config", return_value=FAKE_LLM_CONFIG)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)
        a2a_views._RUNNERS.clear()
        self.addCleanup(a2a_views._RUNNERS.clear)
        self.addCleanup(a2a_views.STORE.clear)
        # 同上：流式/立即返回的用例都有后台线程，收干净再让测试库 flush
        self.addCleanup(self._join_runners)

    @staticmethod
    def _join_runners():
        from chat import a2a_views

        for runner in list(a2a_views._RUNNERS.values()):
            runner.join_all(timeout=30.0)

    def _bridge(self, req):
        """把 a2a_client 的 urllib 请求转交给 Django test client。"""
        from django.test import Client

        url = req.full_url.replace("http://testserver", "")
        if req.get_method() == "POST":
            headers = {k: v for k, v in req.headers.items()
                       if k.lower() not in ("content-type", "content-length")}
            resp = Client().post(url, data=req.data,
                                 content_type="application/json",
                                 **{f"HTTP_{k.replace('-', '_').upper()}": v
                                    for k, v in headers.items()})
        else:
            resp = Client().get(url)

        # StreamingHttpResponse（SSE）没有 .content，要拼 streaming_content
        if getattr(resp, "streaming", False):
            body = b"".join(c.encode() if isinstance(c, str) else c
                            for c in resp.streaming_content)
        else:
            body = resp.content
        return _FakeHttpResp(body)

    def _urlopen(self, req, **kw):
        """给 urllib.request.urlopen 用的替身：接受 URL 字符串或 Request。"""
        import urllib.request as urlmod

        if not hasattr(req, "full_url"):
            req = urlmod.Request(req)
        return self._bridge(req)

    def test_card_and_guide_are_consistent_for_a_client(self):
        """客户端只读卡片和指南就该知道怎么连：绑定、版本、方法名。"""
        from agent_engine.a2a.client import A2AClient

        client = A2AClient("http://testserver")

        with patch("urllib.request.urlopen", side_effect=self._urlopen):
            card = client.agent_card()
            iface = client.interface()
            guide = client.connection_guide()

        self.assertEqual(card["name"], "智能体 MVP")
        self.assertEqual(iface["protocolBinding"], "JSONRPC")
        self.assertEqual(iface["protocolVersion"], proto.PROTOCOL_MAJOR_MINOR)
        self.assertEqual(guide["protocolVersion"], proto.PROTOCOL_VERSION)
        self.assertEqual(guide["requiredHeaders"]["A2A-Version"], iface["protocolVersion"])

    def test_client_send_message_roundtrip(self):
        """客户端发一条消息，能拿到终态与产物，并且事后还能复取到。"""
        from agent_engine.a2a.client import A2AClient, _text_of

        client = A2AClient("http://testserver")

        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)), \
                patch("urllib.request.urlopen", side_effect=self._urlopen):
            result = client.send_message("算 (3+5)*7", context_id="ctx-ref")

            task = result["task"]
            self.assertEqual(task["status"]["state"], "TASK_STATE_COMPLETED")
            self.assertEqual(_text_of(task), "结果是 56")

            # 关键：客户端用 GetTask 复取，产物还在（流式那条路径的 bug 就在这里暴露）
            again = client.get_task(task["id"])
            self.assertEqual(again["artifacts"], task["artifacts"])

            listed = client.list_tasks(context_id="ctx-ref")
            self.assertEqual(listed["totalSize"], 1)

    def test_client_streaming_roundtrip(self):
        """流式：最后一条终态之前必须已经收到 artifact。"""
        from agent_engine.a2a.client import A2AClient

        client = A2AClient("http://testserver")

        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)), \
                patch("urllib.request.urlopen", side_effect=self._urlopen):
            results = list(client.send_streaming("算", context_id="ctx-ref-stream"))

        kinds = [next(iter(r)) for r in results]
        self.assertIn("artifactUpdate", kinds)
        self.assertIn("statusUpdate", kinds)
        last_artifact = max(i for i, k in enumerate(kinds) if k == "artifactUpdate")
        last_terminal = max(i for i, r in enumerate(results)
                            if proto.is_terminal_status_event(r))
        self.assertLess(last_artifact, last_terminal)
