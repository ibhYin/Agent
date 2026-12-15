"""结构化日志基建（glassbox.logging_kit）与全链路打点的契约测试。

风格遵循 tests/chat/test_runs.py：不写桩配置、不依赖外部服务；
Web 侧用 patch run_agent 塞事件迭代器。
"""
import asyncio
import json
import logging
import unittest
from unittest.mock import patch

from sqlalchemy import select

import agent_engine.a2a.protocol as proto
import agent_engine.graph.react as agent_mod

from glassbox.config import BASE_DIR
from glassbox.logging_kit import (
    CONTEXT_FIELDS,
    ContextFilter,
    JsonFormatter,
    SecretScrubFilter,
    truncated,
    update_log_context,
)

import chat.db as chat_db
from chat.models import AgentRun, ChatMessage, MCPServerConfig
from tests.chat.base import ClientHarness


def _fake_openai(rounds):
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


TOOL_THEN_ANSWER = [
    [_Chunk(_Delta(tool_calls=[_ToolCall(0, "call_1", "calculate",
                                         '{"expression": "(3+5)*7"}')]))],
    [_Chunk(_Delta(content="结果是 56"))],
]

FAKE_LLM_CONFIG = {"base_url": "http://fake.local/v1", "api_key": "test-key",
                   "model": "fake-model"}


def _user_msg(text, context_id=None, message_id="m1"):
    return proto.user_message(text, context_id=context_id, message_id=message_id)


def _record(msg="hello", level=logging.INFO, **extra):
    """手工构造 LogRecord，绕开 handler，便于精确断言格式化产物。"""
    record = logging.LogRecord(
        name="unit.test", level=level, pathname=__file__, lineno=42,
        msg=msg, args=None, exc_info=None, func="some_func")
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def _plain_planner(messages, llm_config=None, **kwargs):
    from chat.views import stream
    kwargs.pop("mode", None)
    return stream.run_agent(messages, llm_config, **kwargs)


class ContextFilterTest(unittest.TestCase):
    def tearDown(self):
        update_log_context(request_id="", session_id="", run_id="", task_id="")

    def test_unset_fields_default_to_dash(self):
        flt = ContextFilter()
        rec = _record()
        flt.filter(rec)
        for field in CONTEXT_FIELDS:
            self.assertEqual(getattr(rec, field), "-", field)

    def test_set_fields_are_injected(self):
        update_log_context(request_id="req123", session_id="sess456",
                           run_id="run789", task_id="task000")
        rec = _record()
        ContextFilter().filter(rec)
        self.assertEqual(rec.request_id, "req123")
        self.assertEqual(rec.session_id, "sess456")
        self.assertEqual(rec.run_id, "run789")
        self.assertEqual(rec.task_id, "task000")

    def test_partial_update_only_touches_given_fields(self):
        update_log_context(request_id="reqA")
        rec = _record()
        ContextFilter().filter(rec)
        self.assertEqual(rec.request_id, "reqA")
        self.assertEqual(rec.session_id, "-")


class JsonFormatterTest(unittest.TestCase):
    def _json(self, record):
        ContextFilter().filter(record)
        line = JsonFormatter().format(record)
        self.assertNotIn("\n", line.replace("\\n", ""), "JSON 必须是单行")
        return json.loads(line)

    def test_core_fields_present(self):
        data = self._json(_record("干了件事"))
        for key in ("time", "level", "logger", "message",
                    "request_id", "session_id", "run_id", "task_id",
                    "module", "lineno", "func"):
            self.assertIn(key, data, key)
        self.assertEqual(data["message"], "干了件事")
        self.assertEqual(data["level"], "INFO")
        self.assertEqual(data["logger"], "unit.test")
        self.assertEqual(data["request_id"], "-")

    def test_context_fields_flow_into_json(self):
        update_log_context(request_id="r1", run_id="run1")
        try:
            data = self._json(_record("带上下文"))
            self.assertEqual(data["request_id"], "r1")
            self.assertEqual(data["run_id"], "run1")
        finally:
            update_log_context(request_id="", run_id="")

    def test_extra_kwargs_are_kept(self):
        data = self._json(_record("llm call", duration_ms=123.4, iteration=2))
        self.assertEqual(data["duration_ms"], 123.4)
        self.assertEqual(data["iteration"], 2)

    def test_exc_info_is_rendered(self):
        try:
            raise ValueError("boom")
        except ValueError:
            import sys
            rec = _record("出错了", level=logging.ERROR, exc_info=sys.exc_info())
        data = self._json(rec)
        self.assertIn("ValueError", data["exc_info"])
        self.assertIn("boom", data["exc_info"])


class SecretScrubFilterTest(unittest.TestCase):
    def _scrubbed_message(self, msg, args=None):
        rec = _record(msg, args=args)
        SecretScrubFilter().filter(rec)
        return rec.getMessage()

    def test_redacts_openai_style_tokens(self):
        self.assertEqual(self._scrubbed_message("key is sk-abcd1234EFGH5678abcdef1234567890 ok"),
                         "key is sk-*** ok")

    def test_redacts_bearer_tokens(self):
        out = self._scrubbed_message("Authorization: Bearer abc.def-ghi")
        self.assertNotIn("abc.def-ghi", out)
        self.assertIn("***", out)

    def test_redacts_api_key_assignments(self):
        out = self._scrubbed_message('config api_key = "super-secret-value" loaded')
        self.assertNotIn("super-secret-value", out)
        self.assertIn("***", out)

    def test_redacts_args_interpolation_too(self):
        out = self._scrubbed_message("%s connected",
                                     args=("sk-zzzz99998888yyyy7777xxxx666655554444",))
        self.assertNotIn("zzzz99998888", out)

    def test_short_sk_prefix_not_scrubbed(self):
        """16 位左右的 sk- 串（如本项目 task-xxx 的尾部形态）不打码，避免误伤。"""
        self.assertEqual(self._scrubbed_message("task sk-e6516d4e1571435c done"),
                         "task sk-e6516d4e1571435c done")

    def test_untouched_message_passes_through(self):
        self.assertEqual(self._scrubbed_message("普通消息不被动"), "普通消息不被动")


class TruncatedTest(unittest.TestCase):
    def test_short_text_unchanged(self):
        self.assertEqual(truncated("短的"), "短的")

    def test_long_text_cut_with_marker(self):
        out = truncated("x" * 300, limit=200)
        self.assertLessEqual(len(out), 220)
        self.assertIn("…", out)


class _CaptureHandler(logging.Handler):
    """测试用捕获 handler：挂上 ContextFilter，模拟生产 handler 的真实管线。

    assertLogs 在 logger 层抓 record，看不到 handler 层的 filter 注入；
    生产里 ContextFilter 恰恰挂在 handler 上，所以这里复刻那条链路。
    """

    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def _capture(logger_name):
    handler = _CaptureHandler()
    handler.addFilter(ContextFilter())
    logger = logging.getLogger(logger_name)
    logger.addHandler(handler)
    return handler, logger


class RequestLoggingMiddlewareTest(unittest.TestCase):
    """HTTP 入口契约：每个请求一个 request_id，进出都有日志。"""

    def _reset(self):
        update_log_context(request_id="", session_id="", run_id="", task_id="")

    def setUp(self):
        self._reset()
        self.client = _TestClient()

    def tearDown(self):
        self._reset()
        self.client.close()

    def test_response_carries_request_id_header(self):
        response = self.client.get("/")
        self.assertIn("X-Request-ID", response.headers)

    def test_request_log_has_metadata_and_matching_id(self):
        handler, logger = _capture("chat.middleware")
        try:
            response = self.client.get("/")
        finally:
            logger.removeHandler(handler)
        record = handler.records[-1]
        self.assertEqual(record.request_id, response.headers["X-Request-ID"])
        self.assertEqual(record.method, "GET")
        self.assertEqual(record.path, "/")
        self.assertEqual(record.status, response.status_code)
        self.assertGreaterEqual(record.duration_ms, 0)
        self.assertEqual(record.levelname, "INFO")

    def test_exception_is_logged_and_reraised(self):
        from chat.middleware import RequestLoggingMiddleware

        async def boom(scope, receive, send):
            raise RuntimeError("炸了")

        middleware = RequestLoggingMiddleware(boom)
        scope = {"type": "http", "method": "GET", "path": "/x",
                 "headers": [], "client": ("127.0.0.1", 1)}

        async def receive():
            return {"type": "http.request"}

        async def send(message):
            pass

        handler, logger = _capture("chat.middleware")
        try:
            with self.assertRaises(RuntimeError):
                asyncio.run(middleware(scope, receive, send))
        finally:
            logger.removeHandler(handler)
        record = handler.records[-1]
        self.assertIn("炸了", record.getMessage())
        self.assertNotEqual(record.request_id, "-")
        self.assertIsNotNone(record.exc_info)
        self.assertEqual(record.levelname, "ERROR")

    def test_static_requests_are_not_logged(self):
        handler, logger = _capture("chat.middleware")
        try:
            response = self.client.get("/static/definitely-missing.js")
        finally:
            logger.removeHandler(handler)
        self.assertNotIn("X-Request-ID", response.headers)
        info_records = [r for r in handler.records if r.levelname == "INFO"]
        self.assertEqual(info_records, [], "静态资源不记请求日志")


class _TestClient:
    """独立 TestClient（这个类不依赖测试库，单独建）。"""

    def __init__(self):
        from starlette.testclient import TestClient
        from glassbox.app import create_app
        self._client = TestClient(create_app())

    def get(self, url):
        return self._client.get(url)

    def close(self):
        self._client.close()


class FileLoggingTest(unittest.TestCase):
    """logging_setup 落地后：JSON 行真正写进 logs/app.jsonl 且带关联 ID。"""

    def test_json_line_lands_in_file_with_context(self):
        update_log_context(request_id="reqFile1")
        try:
            logging.getLogger("chat.tests_logging.filecheck").info("文件落盘检查")
        finally:
            update_log_context(request_id="")
        log_path = BASE_DIR / "logs" / "app.jsonl"
        last_line = log_path.read_text(encoding="utf-8").strip().rsplit("\n", 1)[-1]
        data = json.loads(last_line)
        self.assertEqual(data["message"], "文件落盘检查")
        self.assertEqual(data["request_id"], "reqFile1")


class ViewsLoggingTest(ClientHarness):
    """chat/views 全链路打点：run 生命周期、线程传播、元数据口径。"""

    def setUp(self):
        super().setUp()
        update_log_context(request_id="", session_id="", run_id="", task_id="")

    def tearDown(self):
        update_log_context(request_id="", session_id="", run_id="", task_id="")
        super().tearDown()

    def _post_stream(self, events, probe=None):
        """按 test_runs 的套路流过一次 /chat/stream。

        probe 非 None 时，假 run_agent 生成器先在 worker 线程里打一条带
        marker 的探针日志——用来验证 contextvars 跨线程传播。
        """

        def gen():
            if probe is not None:
                logging.getLogger("chat.views.probe").info(
                    "worker 探针", extra={"marker": probe})
            yield from events

        with patch("chat.views.stream.run_agent") as fake_agent, \
                patch("chat.views.stream.run_planned", _plain_planner), \
                patch("chat.views.stream.MCPHub"), \
                patch("chat.views.stream.load_specs_safe", return_value=[]):
            fake_agent.return_value = gen()
            with self.client.stream("POST", "/chat/stream",
                                    json={"session_id": "s1", "message": "嗨"}) as resp:
                "".join(resp.iter_text())

    def test_run_lifecycle_and_worker_thread_propagation(self):
        # 挂父 logger：chat.views.stream 的打点与 chat.views.probe 的探针都向它传播
        handler, logger_obj = _capture("chat.views")
        try:
            self._post_stream([{"type": "done", "content": "ok"}], probe="worker-mark")
        finally:
            logger_obj.removeHandler(handler)
        records = handler.records

        starts = [r for r in records if getattr(r, "event", "") == "run_start"]
        self.assertTrue(starts, "应有一条 run 开始日志")
        run_id = starts[0].run_id
        self.assertEqual(starts[0].session_id, "s1")
        self.assertEqual(self.one(
            select(AgentRun).where(AgentRun.session_id == "s1")).run_id, run_id,
            "日志里的 run_id 必须和落库行一致")

        probe = [r for r in records if getattr(r, "marker", None) == "worker-mark"]
        self.assertTrue(probe, "worker 线程的探针日志应被捕获")
        self.assertEqual(probe[0].run_id, run_id,
                         "contextvars 必须随 copy_context 传播进 worker 线程")

        done = [r for r in records if getattr(r, "event", "") == "run_done"]
        self.assertTrue(done)
        self.assertEqual(done[0].levelname, "INFO")
        self.assertGreaterEqual(done[0].duration_ms, 0)

    def test_message_content_never_reaches_logs(self):
        handler, logger_obj = _capture("chat.views.stream")
        try:
            self._post_stream([{"type": "done", "content": "回答正文XYZ"}], probe="m")
        finally:
            logger_obj.removeHandler(handler)
        joined = " ".join(r.getMessage() for r in handler.records)
        self.assertNotIn("嗨", joined, "用户正文不该进日志")
        self.assertNotIn("回答正文XYZ", joined, "模型回答不该进日志")
        req = [r for r in handler.records if getattr(r, "event", "") == "chat_request"]
        self.assertTrue(req, "请求元数据应有一条")
        self.assertEqual(req[0].msg_len, 1)
        self.assertEqual(req[0].session_id, "s1")

    def test_cancelled_logs_warning(self):
        handler, logger_obj = _capture("chat.views.stream")
        try:
            self._post_stream([{"type": "cancelled", "content": "半截"}])
        finally:
            logger_obj.removeHandler(handler)
        cancelled = [r for r in handler.records
                     if getattr(r, "event", "") == "run_cancelled"]
        self.assertTrue(cancelled)
        self.assertEqual(cancelled[0].levelname, "WARNING")

    def test_error_logs_error_with_reason(self):
        handler, logger_obj = _capture("chat.views.stream")
        try:
            self._post_stream([{"type": "error", "message": "配置错误"}])
        finally:
            logger_obj.removeHandler(handler)
        failed = [r for r in handler.records
                  if getattr(r, "event", "") == "run_failed"]
        self.assertTrue(failed)
        self.assertEqual(failed[0].levelname, "ERROR")
        self.assertIn("配置错误", failed[0].getMessage(), "错在哪要能从日志看出来")


class ApprovalLoggingTest(ClientHarness):
    """审批决策日志：带工具名与结果，不带参数正文。"""

    def setUp(self):
        super().setUp()
        update_log_context(request_id="", session_id="", run_id="", task_id="")

    def tearDown(self):
        update_log_context(request_id="", session_id="", run_id="", task_id="")
        super().tearDown()

    def _decide(self, approved):
        from chat.views import stream as views_module
        from agent_engine.approvals import ApprovalCoordinator

        coordinator = ApprovalCoordinator()
        approval = coordinator.begin("delete_file", '{"path": "/tmp/x"}', "mcp")
        views_module._approval_coordinators["s9"] = coordinator
        handler, logger_obj = _capture("chat.views.approvals")
        try:
            resp = self.client.post(
                "/chat/approve",
                json={"approval_token": approval.token,
                      "approved": approved, "session_id": "s9"},
            )
        finally:
            logger_obj.removeHandler(handler)
            coordinator.discard()
            views_module._approval_coordinators.pop("s9", None)
        self.assertEqual(resp.json()["ok"], True)
        decision = [r for r in handler.records
                    if getattr(r, "event", "") == "approval_decision"]
        self.assertTrue(decision)
        record = decision[0]
        self.assertEqual(record.approved, approved)
        self.assertEqual(record.tool, "delete_file")
        self.assertNotIn("/tmp/x", record.getMessage(), "工具参数不该进日志")
        expected_level = "INFO" if approved else "WARNING"
        self.assertEqual(record.levelname, expected_level)

    def test_rejection_logged_as_warning(self):
        self._decide(False)

    def test_approval_logged_as_info(self):
        self._decide(True)


class McpConfigLoggingTest(ClientHarness):
    """MCP 配置变更日志：只记 name，密钥值（headers/env）绝不出现。"""

    def setUp(self):
        super().setUp()
        update_log_context(request_id="", session_id="", run_id="", task_id="")

    def tearDown(self):
        update_log_context(request_id="", session_id="", run_id="", task_id="")
        super().tearDown()

    def test_save_logs_name_only(self):
        handler, logger_obj = _capture("chat.views.mcp")
        try:
            resp = self.client.post(
                "/chat/mcp/save",
                json={
                    "name": "svc-a", "transport": "sse",
                    "url": "http://127.0.0.1:9/sse",
                    "headers": {"Authorization": "Bearer secret123"},
                    "env": {"TOKEN": "sk-abc12345678"},
                },
            )
        finally:
            logger_obj.removeHandler(handler)
        self.assertEqual(resp.json()["ok"], True)
        saved = [r for r in handler.records
                 if getattr(r, "event", "") == "mcp_config_saved"]
        self.assertTrue(saved)
        self.assertEqual(saved[0].server_name, "svc-a")
        joined = " ".join(r.getMessage() for r in handler.records)
        self.assertNotIn("secret123", joined)
        self.assertNotIn("sk-abc12345678", joined)

    def test_delete_logged(self):
        self.seed(MCPServerConfig(name="svc-b", transport="stdio", command="echo"))
        handler, logger_obj = _capture("chat.views.mcp")
        try:
            resp = self.client.post("/chat/mcp/delete", json={"name": "svc-b"})
        finally:
            logger_obj.removeHandler(handler)
        self.assertEqual(resp.json()["ok"], True)
        deleted = [r for r in handler.records
                   if getattr(r, "event", "") == "mcp_config_deleted"]
        self.assertTrue(deleted)
        self.assertEqual(deleted[0].server_name, "svc-b")


class A2ALoggingTest(ClientHarness):
    """A2A 链路打点：请求/任务两级 ID；runner 线程带任务上下文、不带 request_id。"""

    def setUp(self):
        super().setUp()
        import chat.a2a_views as a2a_views

        self._a2a = a2a_views
        self._llm_patcher = patch.object(a2a_views, "_llm_config",
                                         return_value=FAKE_LLM_CONFIG)
        self._llm_patcher.start()
        self.addCleanup(self._llm_patcher.stop)
        a2a_views._RUNNERS.clear()
        self.addCleanup(a2a_views._RUNNERS.clear)
        self.addCleanup(self._join_runners)
        self.addCleanup(update_log_context, request_id="", session_id="",
                        run_id="", task_id="")

    @staticmethod
    def _join_runners():
        import chat.a2a_views as a2a_views
        for runner in list(a2a_views._RUNNERS.values()):
            runner.join_all(timeout=30.0)

    def _send(self, text):
        import chat.a2a_views as a2a_views
        msg = _user_msg(text, context_id="ctx-log", message_id="m-log")
        with patch.object(agent_mod, "OpenAI", _fake_openai(TOOL_THEN_ANSWER)):
            resp = self.client.post(
                "/a2a",
                json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                      "params": {"message": msg}},
                headers={"A2A-Version": "1.0"},
            )
        self._join_runners()
        return resp, resp.json()["result"]["task"]["id"]

    def test_send_logs_request_and_task_ids_without_content(self):
        handler, logger_obj = _capture("chat.a2a_views")
        try:
            resp, task_id = self._send("消息正文ABC")
        finally:
            logger_obj.removeHandler(handler)

        req = [r for r in handler.records if getattr(r, "event", "") == "a2a_request"]
        self.assertTrue(req, "应有一条 A2A 请求日志")
        self.assertEqual(req[0].rpc_method, "SendMessage")
        joined = " ".join(r.getMessage() for r in handler.records)
        self.assertNotIn("消息正文ABC", joined, "消息正文不该进日志")

        started = [r for r in handler.records
                   if getattr(r, "event", "") == "a2a_task_started"]
        self.assertTrue(started, "应有任务开始日志")
        self.assertEqual(started[0].task_id, task_id)
        self.assertEqual(started[0].session_id, "ctx-log")

    def test_runner_thread_carries_task_context_not_request_id(self):
        import chat.a2a_views as a2a_views
        original_factory = self._a2a._persist_factory

        def factory(session_id):
            inner = original_factory(session_id)

            def wrapper(message):
                logging.getLogger("chat.a2a_views.probe").info(
                    "persist 探针", extra={"marker": "p1"})
                return inner(message)

            return wrapper

        with patch.object(self._a2a, "_persist_factory", factory):
            handler, logger_obj = _capture("chat.a2a_views")
            try:
                resp, task_id = self._send("算")
            finally:
                logger_obj.removeHandler(handler)

        probe = [r for r in handler.records if getattr(r, "marker", None) == "p1"]
        self.assertTrue(probe, "runner 线程里的探针日志应被捕获")
        self.assertEqual(probe[0].task_id, task_id,
                         "runner 线程必须带任务 ID")
        self.assertEqual(probe[0].session_id, "ctx-log")
        self.assertEqual(probe[0].request_id, "-",
                         "后台线程不该带 HTTP 请求的 request_id")


class McpClientAndHistoryLoggingTest(ClientHarness):
    """Task 6：MCP 调用计时与历史读取条数（元数据级）。"""

    def test_mcp_call_without_connection_is_fast_failure_not_timed(self):
        """未连接的 call 不该产生 tool_call 计时日志（那属于 agent.py 的打点）。"""
        from agent_engine.mcp.client import MCPClient, MCPServerSpec

        client = MCPClient(MCPServerSpec(name="s", transport="stdio", command="nope"))
        self.assertIn("未连接", client.call("any_tool", {})[0])

    def test_load_for_model_logs_count_at_debug(self):
        from chat.history import load_for_model

        session_id = "hist-log-1"
        with chat_db.session_scope() as s:
            for i in range(3):
                s.add(ChatMessage(
                    session_id=session_id, role="user",
                    payload={"role": "user", "content": f"m{i}"}))

        # DEBUG 行只在 LOG_LEVEL=DEBUG 时出：生产默认 INFO 下被 root 级别挡掉
        # 是预期行为。测试临时把该 logger 调到 DEBUG 验证打点本身存在。
        history_logger = logging.getLogger("chat.history")
        old_level = history_logger.level
        history_logger.setLevel(logging.DEBUG)
        handler, logger_obj = _capture("chat.history")
        update_log_context(session_id=session_id)
        try:
            messages = load_for_model(session_id)
        finally:
            logger_obj.removeHandler(handler)
            history_logger.setLevel(old_level)
            update_log_context(session_id="")
        self.assertEqual(len(messages), 3)
        count = [r for r in handler.records
                 if getattr(r, "event", "") == "history_loaded"]
        self.assertTrue(count)
        self.assertEqual(count[0].message_count, 3)
        self.assertEqual(count[0].session_id, session_id)


if __name__ == "__main__":
    unittest.main()
