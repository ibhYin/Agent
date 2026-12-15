"""P5 A2A 端点单测：发现、协议错误形状、任务生命周期、多轮续写。

假模型套路与旧 tests/chat/test_a2a.py 一致：patch agent_engine.graph.react.OpenAI
+ chat.a2a_views._llm_config。旧用例的完整移植在 P6。
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent_engine.a2a.protocol as proto
import agent_engine.graph.react as agent_mod
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from starlette.testclient import TestClient

import chat.db as chat_db
import chat.a2a_views as a2a_views
from chat.db import init_db, make_engine
from chat.models import AgentRun, ChatMessage
from glassbox.app import create_app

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
    [_Chunk(_Delta(tool_calls=[_ToolCall(0, "call_1", "calculate",
                                         '{"expression": "(3+5)*7"}')]))],
    [_Chunk(_Delta(content="结果是 56"))],
]

FAKE_LLM_CONFIG = {"base_url": "http://fake.local/v1", "api_key": "test-key",
                   "model": "fake-model"}


def rpc(method, params=None, rpc_id=1, version=None):
    payload = {"jsonrpc": "2.0", "id": rpc_id, "method": method}
    if params is not None:
        payload["params"] = params
    headers = {"A2A-Version": version} if version else {}
    return headers, payload


class A2ABase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.engine = make_engine(Path(cls._tmp.name) / "a2a.sqlite")
        init_db(cls.engine)
        cls._orig = chat_db.SessionLocal
        chat_db.SessionLocal = sessionmaker(bind=cls.engine, expire_on_commit=False)

    @classmethod
    def tearDownClass(cls):
        chat_db.SessionLocal = cls._orig
        cls.engine.dispose()   # 释放 sqlite 文件句柄，临时目录才能删干净
        cls._tmp.cleanup()

    def setUp(self):
        self.client = TestClient(create_app())
        self._llm_patcher = patch.object(a2a_views, "_llm_config",
                                         return_value=FAKE_LLM_CONFIG)
        self._llm_patcher.start()
        self.addCleanup(self._llm_patcher.stop)
        # 每个测试独立进程内任务表，避免跨测试串任务；水合走真回调（可测断点续跑）
        self._store_patcher = patch.object(a2a_views, "STORE",
                                           a2a_views.TaskStore(
                                               persist=a2a_views._persist_task_run,
                                               load_all=a2a_views._load_task_runs))
        self._store_patcher.start()
        self.addCleanup(self._store_patcher.stop)
        a2a_views._RUNNERS.clear()

    def tearDown(self):
        self.client.close()
        a2a_views._RUNNERS.clear()

    def post(self, payload, headers=None):
        # rpc() 返回 (headers, payload) 元组；直接传 dict 时用 headers 参数
        if isinstance(payload, tuple):
            headers, payload = payload
        return self.client.post("/a2a", json=payload, headers=headers or {})

    def one(self, stmt):
        with chat_db.session_scope() as s:
            return s.scalars(stmt).first()


class DiscoveryTest(A2ABase):
    def test_agent_card(self):
        with patch.object(agent_mod, "OpenAI", fake_openai([[_Chunk(_Delta(content="x"))]])):
            resp = self.client.get("/agent-card.json")
        self.assertEqual(resp.status_code, 200)
        card = resp.json()
        # v1.0：版本在 supportedInterfaces 里，不在顶层
        self.assertEqual(card["supportedInterfaces"][0]["protocolVersion"], "1.0")
        self.assertTrue(card["supportedInterfaces"][0]["url"].endswith("/a2a"))
        self.assertTrue(card["capabilities"]["streaming"])
        self.assertFalse(card["capabilities"]["pushNotifications"])
        self.assertIn("guide", card["documentationUrl"])

    def test_well_known_redirects(self):
        resp = self.client.get("/.well-known/agent-card.json", follow_redirects=False)
        self.assertEqual(resp.status_code, 301)
        self.assertEqual(resp.headers["location"], "/agent-card.json")

    def test_connection_guide(self):
        resp = self.client.get("/a2a/guide")
        self.assertEqual(resp.status_code, 200)
        guide = resp.json()
        self.assertIn("SendMessage", json.dumps(guide))


class ProtocolErrorsTest(A2ABase):
    def test_wrong_method_405(self):
        resp = self.client.get("/a2a")
        self.assertEqual(resp.status_code, 405)
        self.assertIn("只接受 POST", resp.json()["error"])

    def test_parse_error(self):
        resp = self.client.post("/a2a", content=b"{no json",
                                headers={"Content-Type": "application/json"})
        body = resp.json()
        self.assertEqual(body["error"]["code"], proto.ERROR_PARSE)

    def test_batch_rejected(self):
        body = resp = self.post([{"jsonrpc": "2.0", "id": 1, "method": "GetTask"}]).json()
        self.assertEqual(body["error"]["code"], proto.ERROR_INVALID_REQUEST)

    def test_unknown_and_legacy_methods(self):
        self.assertEqual(self.post(rpc("Nope")).json()["error"]["code"],
                         proto.ERROR_METHOD_NOT_FOUND)
        err = self.post(rpc("message/send", {"message": {}})).json()["error"]
        self.assertEqual(err["code"], proto.ERROR_METHOD_NOT_FOUND)
        self.assertEqual(err["data"][0]["metadata"]["useInstead"], "SendMessage")

    def test_version_header_mismatch(self):
        err = self.post(rpc("GetTask", {"id": "x"}, rpc_id=7,
                            version="0.3")).json()
        self.assertEqual(err["error"]["code"], proto.ERROR_VERSION_NOT_SUPPORTED)
        self.assertEqual(err["id"], 7)   # 版本错误也回显客户端 id

    def test_missing_version_header_passes(self):
        resp = self.post(rpc("GetTask", {"id": "nope"}))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["error"]["code"], proto.ERROR_TASK_NOT_FOUND)


class SendMessageFlowTest(A2ABase):
    def test_blocking_send_completes_and_persists(self):
        """阻塞式 SendMessage：跑完返回 task 终态；对话落库可被网页继续。"""
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            resp = self.post(rpc("SendMessage", {"message": proto.user_message(
                "计算 (3+5)*7", context_id="ctx-flow", message_id="m1")}))
        body = resp.json()
        self.assertIsNone(body.get("error"), body)
        task = body["result"]["task"]
        self.assertEqual(task["status"]["state"], proto.COMPLETED)
        self.assertEqual(task["artifacts"][0]["parts"][0]["text"], "结果是 56")

        # 对话本体落库（与网页共用 ChatSession/ChatMessage）
        msgs = chat_db.SessionLocal().scalars(select(ChatMessage).where(
            ChatMessage.session_id == "ctx-flow").order_by(ChatMessage.id)).all()
        self.assertEqual(msgs[0].payload["content"], "计算 (3+5)*7")

    def test_streaming_send_yields_jsonrpc_envelopes(self):
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            with self.client.stream(
                    "POST", "/a2a",
                    json={"jsonrpc": "2.0", "id": 1, "method": "SendStreamingMessage",
                          "params": {"message": proto.user_message(
                              "计算 (3+5)*7", context_id="ctx-stream", message_id="m1")}},
                    headers={"A2A-Version": "1.0"}) as resp:
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.headers["content-type"].split(";")[0],
                                 "text/event-stream")
                self.assertEqual(resp.headers["cache-control"], "no-cache")
                raw = "".join(resp.iter_text())
        events = [json.loads(line[len("data: "):])
                  for line in raw.split("\n\n") if line.startswith("data: ")]
        self.assertGreaterEqual(len(events), 2)
        # 末尾事件可能是 artifact（推 artifact 与状态变化的时序有竞态），
        # 找最后一个带 status 的信封断言终态
        statuses = [e["result"]["statusUpdate"]["status"]
                    for e in events if "statusUpdate" in e["result"]]
        self.assertGreaterEqual(len(statuses), 1)
        self.assertEqual(statuses[-1]["state"], proto.COMPLETED)

    def test_return_immediately(self):
        # patch 必须罩住整个后台执行期：OpenAI 客户端是执行线程惰性构造的，
        # patch 一退出线程就会去连真的 fake.local
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            resp = self.post(rpc("SendMessage", {
                "message": proto.user_message("算一下", context_id="ctx-now", message_id="m1"),
                "configuration": {"returnImmediately": True}}))
            task = resp.json()["result"]["task"]
            task_id = task["id"]
            # 任务在后台继续：GetTask 轮询直到终态（result 直接是 Task）
            deadline = __import__("time").time() + 15
            while __import__("time").time() < deadline:
                got = self.post(rpc("GetTask", {"id": task_id})).json()["result"]
                if got["status"]["state"] == proto.COMPLETED:
                    break
                __import__("time").sleep(0.1)
        self.assertEqual(got["status"]["state"], proto.COMPLETED)

    def test_task_not_found_and_cancel(self):
        err = self.post(rpc("GetTask", {"id": "nope"})).json()["error"]
        self.assertEqual(err["code"], proto.ERROR_TASK_NOT_FOUND)

        # 建一个任务跑到终态：终态不可取消（patch 同样要罩住后台执行）
        with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
            self.post(rpc("SendMessage", {
                "message": proto.user_message("占位", context_id="ctx-cancel", message_id="m1"),
                "configuration": {"returnImmediately": True}}))
            tasks = self.post(rpc("ListTasks", {"contextId": "ctx-cancel"})).json()["result"]
            task_id = tasks["tasks"][0]["id"]
            deadline = __import__("time").time() + 15
            while __import__("time").time() < deadline:
                got = self.post(rpc("GetTask", {"id": task_id})).json()["result"]
                if got["status"]["state"] == proto.COMPLETED:
                    break
                __import__("time").sleep(0.1)
        err = self.post(rpc("CancelTask", {"id": task_id})).json()["error"]
        self.assertEqual(err["code"], proto.ERROR_TASK_NOT_CANCELABLE)

    def test_list_tasks_pagination(self):
        # 同一个 contextId 下连开 3 个任务：ListTasks 按 contextId 过滤，
        # 不受同库其他测试的会话影响
        for i in range(3):
            with patch.object(agent_mod, "OpenAI", fake_openai(TOOL_THEN_ANSWER)):
                self.post(rpc("SendMessage", {
                    "message": proto.user_message(f"任务{i}", context_id="ctx-list",
                                                  message_id=f"m{i}")})).json()
        page = self.post(rpc("ListTasks", {"contextId": "ctx-list",
                                           "pageSize": 2})).json()["result"]
        self.assertEqual(len(page["tasks"]), 2)
        self.assertEqual(page["totalSize"], 3)
        self.assertEqual(page["nextPageToken"], "2")
        page2 = self.post(rpc("ListTasks", {"contextId": "ctx-list", "pageSize": 2,
                                            "pageToken": page["nextPageToken"]})).json()["result"]
        self.assertEqual(len(page2["tasks"]), 1)
        self.assertEqual(page2["nextPageToken"], "")

    def test_unsupported_operations(self):
        self.assertEqual(self.post(rpc("SubscribeToTask", {"id": "x"})).json()
                         ["error"]["code"], proto.ERROR_UNSUPPORTED_OPERATION)
        self.assertEqual(self.post(rpc("CreateTaskPushNotificationConfig", {})).json()
                         ["error"]["code"], proto.ERROR_PUSH_NOT_SUPPORTED)
        self.assertEqual(self.post(rpc("GetExtendedAgentCard", {})).json()
                         ["error"]["code"], proto.ERROR_UNSUPPORTED_OPERATION)


class ResumeFlowTest(A2ABase):
    def test_interrupted_task_resumes_with_text(self):
        """重启中断的任务：带 taskId 发文本 → 断点续跑（引擎收到 ResumePoint）。"""
        # 先手动在库里留一条 interrupted 的 A2A 任务快照（模拟重启前）
        with chat_db.session_scope() as s:
            s.add(AgentRun(run_id="task-old", kind="a2a", session_id="ctx-old",
                           state="interrupted",
                           checkpoint={"v": 2, "iteration": 1, "usage": {},
                                       "awaiting": None, "plan": None},
                           history=[], artifacts=[]))
        # STORE 已换成真回调实例：首次 get 懒水合会从库里读回 task-old

        seen = {}

        def fake(history, llm_config, **kwargs):
            seen["resume"] = kwargs.get("resume")
            yield {"type": "done", "content": "续跑完成"}

        # TaskRunner 执行线程调用的是 server 模块直连导入的 run_agent
        # （from agent_engine.graph.react import run_agent），patch 要落到 server 上
        from agent_engine.a2a import server as a2a_server
        with patch.object(a2a_server, "run_agent", fake):
            resp = self.post(rpc("SendMessage", {"message": {
                "messageId": "m2", "role": proto.ROLE_USER,
                "parts": [proto.text_part("接着来")],
                "taskId": "task-old", "contextId": "ctx-old"}}))
        body = resp.json()
        self.assertIsNone(body.get("error"), body)
        task = body["result"]["task"]
        self.assertEqual(task["status"]["state"], proto.COMPLETED)
        self.assertIsNotNone(seen["resume"])


if __name__ == "__main__":
    unittest.main()
