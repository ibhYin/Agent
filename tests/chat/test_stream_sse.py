"""P4 SSE 流式链路单测：事件线格式、落库、运行状态机、审批握手、断点恢复。

假模型套路与引擎测试一致：patch chat.views.stream.run_agent / run_planned /
MCPHub，不真调 LLM、不真连 MCP。
"""
import asyncio
import json
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request as StarletteRequest
from starlette.testclient import TestClient

import chat.db as chat_db
import chat.views.runs as runs_mod
import chat.views.stream as stream_mod
from chat.db import init_db, make_engine
from chat.models import AgentRun, ChatMessage, ChatSession, SkillMode
from glassbox.app import create_app


def fake_agent(events, block_until=None):
    """造一个假 run_agent：吐完 events 就结束；block_until 给了就先阻塞。

    返回的函数签名与引擎 run_agent 一致（history, llm_config, **kwargs）。
    """
    def _fake(history, llm_config, **kwargs):
        if block_until is not None:
            block_until.wait(timeout=30)
        yield from events
    return _fake


class SSEBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.engine = make_engine(Path(cls._tmp.name) / "sse.sqlite")
        init_db(cls.engine)
        cls._orig = chat_db.SessionLocal
        chat_db.SessionLocal = sessionmaker(bind=cls.engine, expire_on_commit=False)

    @classmethod
    def tearDownClass(cls):
        chat_db.SessionLocal = cls._orig
        cls._tmp.cleanup()

    def setUp(self):
        self.client = TestClient(create_app())
        self.sid = uuid.uuid4().hex

    def tearDown(self):
        self.client.close()

    def one(self, stmt):
        with chat_db.session_scope() as s:
            return s.scalars(stmt).first()

    def messages(self):
        with chat_db.session_scope() as s:
            rows = list(s.scalars(select(ChatMessage).where(
                ChatMessage.session_id == self.sid).order_by(ChatMessage.id)))
        return [r.payload for r in rows]

    def post_stream(self, payload):
        """发一条消息并收齐整个 SSE 流，返回 (事件列表, 原始文本)。"""
        payload = {**payload, "session_id": payload.get("session_id") or self.sid}
        with self.client.stream("POST", "/chat/stream", json=payload) as resp:
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers["content-type"].split(";")[0], "text/event-stream")
            raw = "".join(resp.iter_text())
        events = []
        for chunk in raw.split("\n\n"):
            chunk = chunk.strip()
            if chunk.startswith("data: "):
                events.append(json.loads(chunk[len("data: "):]))
        return events, raw


class HappyPathTest(SSEBase):
    def test_sse_format_persistence_and_run_state(self):
        """正常一轮：SSE 线格式、消息落库、done 落最终回答、run 翻 completed。"""
        events = [
            {"type": "text_delta", "content": "你"},
            {"type": "text_delta", "content": "好"},
            {"type": "message", "message": {"role": "assistant", "content": "你好"}},
            {"type": "done", "content": "你好"},
        ]
        with patch.object(stream_mod, "run_planned", fake_agent(events)), \
             patch.object(stream_mod, "run_agent", fake_agent(events)), \
             patch.object(stream_mod, "MCPHub") as hub_cls:
            hub_cls.return_value.close = lambda: None
            events_out, raw = self.post_stream({"message": "打个招呼",
                                                "orchestration": "off"})

        # 线格式：data: 行 + 中文原文（ensure_ascii=False）
        self.assertIn('data: {"type": "text_delta", "content": "你"}', raw)
        self.assertEqual([e["type"] for e in events_out][-1], "done")

        # 用户原文 + 最终回答都落库
        msgs = self.messages()
        self.assertEqual(msgs[0]["role"], "user")
        self.assertEqual(msgs[0]["content"], "打个招呼")
        self.assertEqual(msgs[-1]["role"], "assistant")
        self.assertEqual(msgs[-1]["content"], "你好")

        # run 记录：completed
        run = self.one(select(AgentRun).where(AgentRun.session_id == self.sid))
        self.assertEqual(run.state, "completed")

    def test_message_and_done_both_persisted(self):
        """message（assistant 工具调用消息）与 done（最终回答）各自落一条，
        引擎的真实事件形态里 done 只带最终回答文本。"""
        events = [
            {"type": "message", "message": {"role": "assistant", "content": None,
                                            "tool_calls": [{"id": "c1"}]}},
            {"type": "done", "content": "最终回答"},
        ]
        with patch.object(stream_mod, "run_planned", fake_agent(events)), \
             patch.object(stream_mod, "run_agent", fake_agent(events)), \
             patch.object(stream_mod, "MCPHub") as hub_cls:
            hub_cls.return_value.close = lambda: None
            self.post_stream({"message": "问", "orchestration": "off"})
        assistant = [m for m in self.messages() if m["role"] == "assistant"]
        self.assertEqual(len(assistant), 2)
        self.assertEqual(assistant[-1]["content"], "最终回答")


class ErrorPathTest(SSEBase):
    def test_agent_exception_becomes_error_event_and_failed_run(self):
        def boom(history, llm_config, **kwargs):
            raise RuntimeError("上游 500")
            yield  # pragma: no cover

        with patch.object(stream_mod, "run_planned", boom), \
             patch.object(stream_mod, "run_agent", boom), \
             patch.object(stream_mod, "MCPHub") as hub_cls:
            hub_cls.return_value.close = lambda: None
            events, _ = self.post_stream({"message": "hi", "orchestration": "off"})
        kinds = [e["type"] for e in events]
        self.assertIn("error", kinds)
        run = self.one(select(AgentRun).where(AgentRun.session_id == self.sid))
        self.assertEqual(run.state, "failed")
        self.assertIn("执行出错", run.error)


class CancelledPathTest(SSEBase):
    def test_cancelled_event_persists_half_answer(self):
        """cancelled 事件：run 翻 interrupted，半截回答落库（历史自洽）。"""
        events = [
            {"type": "text_delta", "content": "写到一半"},
            {"type": "cancelled", "content": "写到一半"},
        ]
        with patch.object(stream_mod, "run_planned", fake_agent(events)), \
             patch.object(stream_mod, "run_agent", fake_agent(events)), \
             patch.object(stream_mod, "MCPHub") as hub_cls:
            hub_cls.return_value.close = lambda: None
            self.post_stream({"message": "hi", "orchestration": "off"})
        run = self.one(select(AgentRun).where(AgentRun.session_id == self.sid))
        self.assertEqual(run.state, "interrupted")
        self.assertEqual(self.messages()[-1]["content"], "写到一半")


class HeartbeatTest(SSEBase):
    def test_keepalive_comment_during_silence(self):
        """模型沉默期间每 1 秒发心跳注释行（浏览器忽略、代理不超时）。"""
        release = threading.Event()
        threading.Timer(2.5, release.set).start()   # 沉默 2.5 秒后放行
        events = [{"type": "done", "content": "迟到的回答"}]
        try:
            with patch.object(stream_mod, "run_planned", fake_agent(events, block_until=release)), \
                 patch.object(stream_mod, "run_agent", fake_agent(events, block_until=release)), \
                 patch.object(stream_mod, "MCPHub") as hub_cls:
                hub_cls.return_value.close = lambda: None
                _, raw = self.post_stream({"message": "hi", "orchestration": "off"})
        finally:
            release.set()
        self.assertGreaterEqual(raw.count(": keep-alive"), 1)


class GeneratorCloseTest(SSEBase):
    def test_closing_generator_runs_cleanup_chain(self):
        """客户端断开 = 框架关闭生成器：finally 链置取消、排干落库、兜底 interrupted。

        直接调端点拿 StreamingResponse，手动 close 生成器（starlette 断开时
        做的就是这件事），断言「只落库不推送」的排干语义。
        """
        release = threading.Event()
        post_cancel_events = [
            {"type": "tool_result", "name": "echo", "result": "（已取消：该工具未执行）"},
            {"type": "cancelled", "content": "半截"},
        ]

        def blocking_agent(history, llm_config, **kwargs):
            release.wait(timeout=30)               # 模拟卡住的引擎
            # 取消后引擎补占位事件：只应落库、不应出现在已断开的流里
            yield from post_cancel_events

        payload = {"message": "hi", "session_id": self.sid, "orchestration": "off"}
        with patch.object(stream_mod, "run_planned", blocking_agent), \
             patch.object(stream_mod, "run_agent", blocking_agent), \
             patch.object(stream_mod, "MCPHub") as hub_cls, \
             patch.object(stream_mod, "load_specs_safe", return_value=[]):
            hub_cls.return_value.close = lambda: None

            async def call_endpoint():
                scope = {"type": "http", "method": "POST", "path": "/chat/stream",
                         "headers": [], "client": ("127.0.0.1", 1), "query_string": b""}
                return await stream_mod.chat_stream(StarletteRequest(scope), payload)

            resp = asyncio.run(call_endpoint())
            agen = resp.body_iterator              # _sse_body 异步包裹层
            first = asyncio.run(agen.__anext__())  # 心跳（引擎还在阻塞）
            self.assertTrue(first.startswith(":") or first.startswith("data: "))
            release.set()                          # 先放行引擎，让它把补偿事件放进队列
            asyncio.run(agen.aclose())             # ← 客户端断开等价物（穿透到底层生成器）

        # 兜底：终态没送到 → interrupted
        run = self.one(select(AgentRun).where(AgentRun.session_id == self.sid))
        self.assertEqual(run.state, "interrupted")
        # 排干的事件落了库（cancelled.content → assistant 消息），用户消息也在
        contents = [m.get("content") for m in self.messages()]
        self.assertIn("hi", contents)
        self.assertIn("半截", contents)


class ApprovalHandshakeTest(SSEBase):
    def test_cross_request_approval_flow(self):
        """两条 HTTP 请求的碰面：stream 弹 approval_required 并阻塞在协调器上，
        另一条 /chat/approve 凭 token 放行，流程继续到 done。"""
        from agent_engine.approvals import ApprovalCoordinator

        token_holder = {}
        events_seen = []

        def approval_agent(history, llm_config, **kwargs):
            coordinator: ApprovalCoordinator = kwargs["approvals"]
            approval = coordinator.begin("echo", "{}", "local")
            token = approval.token
            token_holder["token"] = token
            yield {"type": "approval_required", "approval_token": token,
                   "name": "echo"}
            decision = coordinator.wait(approval)
            approved = bool(decision and decision.decision)
            yield {"type": "approval_done", "approved": approved}
            yield {"type": "done", "content": "已批准" if approved else "被拒绝"}

        bg_client = TestClient(create_app())

        def run_stream():
            with bg_client.stream("POST", "/chat/stream",
                                  json={"message": "删一条数据", "session_id": self.sid,
                                        "orchestration": "off"}) as resp:
                for line in resp.iter_lines():
                    if line.startswith("data: "):
                        events_seen.append(json.loads(line[len("data: "):]))
            bg_client.close()

        with patch.object(stream_mod, "run_planned", approval_agent), \
             patch.object(stream_mod, "run_agent", approval_agent), \
             patch.object(stream_mod, "MCPHub") as hub_cls, \
             patch.object(stream_mod, "load_specs_safe", return_value=[]):
            hub_cls.return_value.close = lambda: None
            worker = threading.Thread(target=run_stream, daemon=True)
            worker.start()

            # 等 token 出现（approval_required 已弹出、引擎正阻塞在 wait 上）
            deadline = time.time() + 20
            while "token" not in token_holder and time.time() < deadline:
                time.sleep(0.05)
            self.assertIn("token", token_holder)

            # 凭 token 批准（默认拒绝：approved 缺省 False）
            resp = self.client.post("/chat/approve", json={
                "session_id": self.sid, "approval_token": token_holder["token"],
                "approved": True})
            self.assertEqual(resp.json(), {"ok": True, "approved": True})

            worker.join(timeout=30)
        self.assertFalse(worker.is_alive(), "审批放行后流应正常收尾")

        kinds = [e["type"] for e in events_seen]
        self.assertIn("approval_required", kinds)
        done = next(e for e in events_seen if e["type"] == "done")
        self.assertEqual(done["content"], "已批准")

        # 流结束后登记表已摘除：再发任意 token 都是 404
        resp = self.client.post("/chat/approve", json={
            "session_id": self.sid, "approval_token": "猜的"})
        self.assertEqual(resp.status_code, 404)

    def test_approve_defaults_to_reject(self):
        """approved 缺省 = 拒绝（这个端点的默认值必须是"不执行"）。"""
        from agent_engine.approvals import ApprovalCoordinator
        decision_holder = {}

        def approval_agent(history, llm_config, **kwargs):
            coordinator: ApprovalCoordinator = kwargs["approvals"]
            approval = coordinator.begin("echo", "{}", "local")
            token_holder["token"] = approval.token
            yield {"type": "approval_required", "approval_token": approval.token}
            decision_holder["decision"] = coordinator.wait(approval)
            yield {"type": "done", "content": "ok"}

        bg_client = TestClient(create_app())

        def run_stream():
            with bg_client.stream("POST", "/chat/stream",
                                  json={"message": "hi", "session_id": self.sid,
                                        "orchestration": "off"}) as resp:
                for _ in resp.iter_lines():
                    pass
            bg_client.close()

        token_holder = {}
        with patch.object(stream_mod, "run_planned", approval_agent), \
             patch.object(stream_mod, "run_agent", approval_agent), \
             patch.object(stream_mod, "MCPHub") as hub_cls, \
             patch.object(stream_mod, "load_specs_safe", return_value=[]):
            hub_cls.return_value.close = lambda: None
            worker = threading.Thread(target=run_stream, daemon=True)
            worker.start()
            deadline = time.time() + 20
            while "token" not in token_holder and time.time() < deadline:
                time.sleep(0.05)
            # 不带 approved 字段 → 按拒绝处理
            resp = self.client.post("/chat/approve", json={
                "session_id": self.sid, "approval_token": token_holder["token"]})
            self.assertEqual(resp.json()["approved"], False)
            worker.join(timeout=30)
        self.assertFalse(decision_holder["decision"].decision)   # False=拒绝


class DisabledSkillTest(SSEBase):
    def test_disabled_skill_short_circuit(self):
        """/停用技能 直回提示不调 LLM；用户原文与提示都落库。"""
        from agent_engine.graph.react import get_skill_library
        get_skill_library().load_all()          # 确保 skills/ 三个技能已扫描
        SkillMode.set_mode("sqlite-query", "off")

        events, _ = self.post_stream({"message": "/sqlite-query SELECT 1"})
        self.assertEqual(events[-1]["type"], "done")
        self.assertIn("已停用", events[-1]["content"])
        contents = [m.get("content") for m in self.messages()]
        self.assertEqual(contents[0], "/sqlite-query SELECT 1")   # 用户原文
        SkillMode.set_mode("sqlite-query", "both")


class ResumeFlowTest(SSEBase):
    def test_resume_from_checkpoint(self):
        """断点恢复：引擎收到 ResumePoint（iteration 延续），跑完翻 completed。"""
        with chat_db.session_scope() as s:
            s.add(ChatSession(session_id=self.sid))
            s.add(ChatMessage(session_id=self.sid, role="user",
                              payload={"role": "user", "content": "原来的问题"}))
            s.flush()   # 时间戳按真实写入顺序落定（消息先于运行，同一 flush 无先后保证）
            s.add(AgentRun(run_id="res-1", kind="chat", session_id=self.sid,
                           state="interrupted", iteration=2,
                           checkpoint={"v": 2, "iteration": 2, "usage": {},
                                       "awaiting": None, "plan": None}))

        seen = {}

        def fake(history, llm_config, **kwargs):
            seen["resume"] = kwargs.get("resume")
            yield {"type": "done", "content": "续跑完成"}

        with patch.object(stream_mod, "run_planned", fake), \
             patch.object(stream_mod, "run_agent", fake), \
             patch.object(stream_mod, "MCPHub") as hub_cls, \
             patch.object(runs_mod, "load_db_specs_safe", return_value=[]):
            hub_cls.return_value.close = lambda: None
            with self.client.stream("POST", "/chat/runs/resume",
                                    json={"run_id": "res-1"}) as resp:
                self.assertEqual(resp.status_code, 200)
                raw = "".join(resp.iter_text())
        self.assertIn('"type": "done"', raw)

        # ResumePoint 重建：iteration 延续，不是全新一轮
        self.assertIsNotNone(seen["resume"])
        self.assertEqual(seen["resume"].iteration, 2)
        run = self.one(select(AgentRun).where(AgentRun.run_id == "res-1"))
        self.assertEqual(run.state, "completed")

    def test_resume_rejects_non_chat_and_stale(self):
        with chat_db.session_scope() as s:
            s.add(AgentRun(run_id="a2a-r", kind="a2a", session_id="s", state="interrupted"))
            s.add(AgentRun(run_id="done-r", kind="chat", session_id="s2", state="completed"))
        self.assertEqual(self.client.post("/chat/runs/resume",
                                          json={"run_id": "a2a-r"}).status_code, 400)
        self.assertEqual(self.client.post("/chat/runs/resume",
                                          json={"run_id": "done-r"}).status_code, 409)
        self.assertEqual(self.client.post("/chat/runs/resume",
                                          json={"run_id": "不存在"}).status_code, 404)

    def test_plan_confirm_execute_and_stale_plan(self):
        with chat_db.session_scope() as s:
            s.add(ChatSession(session_id=self.sid))
            s.add(ChatMessage(session_id=self.sid, role="user",
                              payload={"role": "user", "content": "规划一轮"}))
            s.flush()
            s.add(AgentRun(run_id="plan-1", kind="chat", session_id=self.sid,
                           state="awaiting_input", iteration=1,
                           checkpoint={"v": 2, "iteration": 1, "usage": {},
                                       "awaiting": None,
                                       "plan": {"phase": "confirm",
                                                "steps": [{"id": 1, "title": "查资料"}]}}))

        seen = {}

        def fake(history, llm_config, **kwargs):
            seen["resume"] = kwargs.get("resume")
            yield {"type": "done", "content": "按计划跑完"}

        with patch.object(stream_mod, "run_planned", fake), \
             patch.object(stream_mod, "run_agent", fake), \
             patch.object(stream_mod, "MCPHub") as hub_cls, \
             patch.object(runs_mod, "load_db_specs_safe", return_value=[]):
            hub_cls.return_value.close = lambda: None
            with self.client.stream("POST", "/chat/runs/plan-confirm",
                                    json={"run_id": "plan-1", "approved": True}) as resp:
                self.assertEqual(resp.status_code, 200)
                self.assertIn('"type": "done"', "".join(resp.iter_text()))

        plan = seen["resume"].plan
        self.assertEqual(plan["phase"], "execute")     # approved=True → execute
        self.assertEqual(plan["steps"], [{"id": 1, "title": "查资料"}])

        # 确认后 phase 已翻 execute，再确认 → 409（防重复提交）
        with chat_db.session_scope() as s:
            row = s.scalars(select(AgentRun).where(AgentRun.run_id == "plan-1")).first()
            row.state = "awaiting_input"
        resp = self.client.post("/chat/runs/plan-confirm",
                                json={"run_id": "plan-1", "approved": False})
        self.assertEqual(resp.status_code, 409)

    def test_plan_confirm_invalid_steps_400(self):
        with chat_db.session_scope() as s:
            s.add(AgentRun(run_id="plan-2", kind="chat", session_id="ps", state="awaiting_input",
                           checkpoint={"v": 2, "iteration": 1, "usage": {}, "awaiting": None,
                                       "plan": {"phase": "confirm", "steps": []}}))
        resp = self.client.post("/chat/runs/plan-confirm", json={
            "run_id": "plan-2", "approved": True,
            "steps": [{"no_id": True}]})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("计划不合法", resp.json()["error"])


if __name__ == "__main__":
    unittest.main()
