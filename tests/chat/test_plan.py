"""规划模式（plan-and-execute）在宿主侧的测试。

引擎本身的行为在 tests/engine/test_planner.py；这里只管宿主怎么接：
1. 模式开关：会话字段、/chat/orchestration、随 /chat/stream 一起切换
2. 运行机制：什么时候走编排器、什么时候走普通循环；计划落检查点；
   待确认的运行状态是 awaiting_input
3. /chat/runs/plan-confirm：同意 / 拒绝 / 改步骤 / 非法步骤
4. /chat/history 把计划附回对应的用户消息

LLM 一律桩掉，绝不往 LLMConfig 写桩配置。其他宿主测试文件用的 plain_planner
也定义在这里：它是"不规划、直接转给普通循环"的编排器桩，让那些只关心普通
循环的旧用例不必各自再写一份。
"""
import json
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import select, update

from agent_engine.graph.checkpoint import ResumePoint

import chat.db as chat_db
from chat.db import utcnow
from chat.models import AgentRun, ChatMessage, ChatSession
from tests.chat.base import ClientHarness


def plain_planner(messages, llm_config=None, **kwargs):
    """编排器的桩：不做判断也不规划，直接转给（同样被桩掉的）run_agent。"""
    from chat.views import stream
    kwargs.pop("mode", None)
    return stream.run_agent(messages, llm_config, **kwargs)


def _plan(phase="confirm", steps=None):
    return {"goal": "帮我做事", "phase": phase, "replans": 0, "steps": steps or [
        {"id": "s1", "title": "查甲", "detail": "", "depends_on": [],
         "status": "pending", "summary": "", "trace": []}]}


def _paused_events(plan=None, iteration=1):
    plan = plan or _plan()
    ckpt = {"v": 2, "iteration": iteration, "usage": {"total_tokens": 12},
            "awaiting": None, "plan": plan}
    return [{"type": "plan", "plan": plan, "reason": "initial"},
            {"type": "checkpoint", **ckpt},
            {"type": "paused", **ckpt}]


class _StreamMixin:
    """SSE 流的收集：POST 一个端点，收齐全部 data 行。"""

    def drain_post(self, url, payload, headers=None):
        with self.client.stream("POST", url, json=payload,
                                headers=headers or {}) as resp:
            self.assertEqual(resp.status_code, 200)
            return "".join(resp.iter_text())


class OrchestrationModeTest(_StreamMixin, ClientHarness):
    def test_default_is_auto(self):
        self.seed_session("s1")
        resp = self.client.get("/chat/history", params={"session_id": "s1"})
        self.assertEqual(resp.json()["orchestration"], "auto")

    def test_save_endpoint(self):
        self.seed_session("s1")
        resp = self.client.post("/chat/orchestration",
                                json={"session_id": "s1", "mode": "plan"})
        self.assertEqual(resp.json(), {"ok": True, "mode": "plan"})
        self.assertEqual(self.one(
            select(ChatSession).where(ChatSession.session_id == "s1")).orchestration,
            "plan")

    def test_save_endpoint_rejects_bad_input(self):
        self.seed_session("s1")
        bad = self.client.post("/chat/orchestration",
                               json={"session_id": "s1", "mode": "yolo"})
        self.assertEqual(bad.status_code, 400)
        missing = self.client.post("/chat/orchestration", json={"mode": "plan"})
        self.assertEqual(missing.status_code, 400)
        unknown = self.client.post("/chat/orchestration",
                                   json={"session_id": "nope", "mode": "plan"})
        self.assertEqual(unknown.status_code, 404)

    def test_stream_switches_mode_for_session(self):
        """模式下拉框随消息一起提交：存回会话，下一轮沿用。"""
        with patch("chat.views.stream.run_planned", plain_planner), \
                patch("chat.views.stream.run_agent",
                      return_value=iter([{"type": "done", "content": "ok"}])), \
                patch("chat.views.stream.MCPHub"), \
                patch("chat.views.stream.load_specs_safe", return_value=[]):
            self.drain_post("/chat/stream",
                            {"session_id": "s1", "message": "嗨", "orchestration": "off"})
        self.assertEqual(self.one(
            select(ChatSession).where(ChatSession.session_id == "s1")).orchestration,
            "off")

    def test_stream_rejects_bad_mode(self):
        resp = self.client.post(
            "/chat/stream",
            json={"session_id": "s1", "message": "嗨", "orchestration": "wat"})
        self.assertEqual(resp.status_code, 400)
        self.assertIsNone(self.one(
            select(ChatSession).where(ChatSession.session_id == "s1")))


class EngineSelectionTest(_StreamMixin, ClientHarness):
    """全新运行看模式；续跑只看检查点里有没有计划。"""

    def _engine(self, events, calls):
        def stub(source):
            def run(*args, **kwargs):
                calls.append((source, kwargs.get("mode"), kwargs.get("resume")))
                return iter(events)
            return run
        return patch("chat.views.stream.run_planned", stub("planned")), \
            patch("chat.views.stream.run_agent", stub("plain"))

    def _stream(self, **extra):
        calls = []
        pl, ag = self._engine([{"type": "done", "content": "ok"}], calls)
        with pl, ag, patch("chat.views.stream.MCPHub"), \
                patch("chat.views.stream.load_specs_safe", return_value=[]):
            self.drain_post("/chat/stream",
                            {"session_id": "s1", "message": "嗨", **extra})
        return calls

    def test_new_run_uses_planner_unless_off(self):
        self.assertEqual(self._stream()[0][0], "planned")
        self.assertEqual(self._stream(orchestration="plan")[0][1], "plan")
        self.assertEqual(self._stream(orchestration="off")[0][0], "plain")

    def test_resume_without_plan_goes_plain_even_in_plan_mode(self):
        self.seed_session("s1", orchestration="plan")
        with chat_db.session_scope() as s:
            s.add(AgentRun(run_id="r1", kind="chat", session_id="s1",
                           state="interrupted",
                           checkpoint={"v": 2, "iteration": 3, "usage": {},
                                       "awaiting": None, "plan": None}))
        calls = []
        pl, ag = self._engine([{"type": "done", "content": "续上了"}], calls)
        with pl, ag, patch("chat.views.stream.MCPHub"), \
                patch("chat.views.runs.load_db_specs_safe", return_value=[]):
            self.drain_post("/chat/runs/resume", {"run_id": "r1"})
        self.assertEqual([c[0] for c in calls], ["plain"], "干了一半的活不重新判断要不要拆分")
        self.assertIsInstance(calls[0][2], ResumePoint)
        self.assertEqual(calls[0][2].iteration, 3)

    def test_resume_with_plan_goes_to_planner(self):
        self.seed_session("s1")
        with chat_db.session_scope() as s:
            s.add(AgentRun(run_id="r1", kind="chat", session_id="s1",
                           state="interrupted",
                           checkpoint={"v": 2, "iteration": 2, "usage": {},
                                       "awaiting": None, "plan": _plan("execute")}))
        calls = []
        pl, ag = self._engine([{"type": "done", "content": "好了"}], calls)
        with pl, ag, patch("chat.views.stream.MCPHub"), \
                patch("chat.views.runs.load_db_specs_safe", return_value=[]):
            self.drain_post("/chat/runs/resume", {"run_id": "r1"})
        self.assertEqual([c[0] for c in calls], ["planned"])
        self.assertEqual(calls[0][2].plan["phase"], "execute")
        self.assertEqual(self.one(select(AgentRun).where(AgentRun.run_id == "r1")).state,
                         "completed")


class PlanStreamTest(_StreamMixin, ClientHarness):
    def _stream_to_confirm(self):
        plan = _plan()
        with patch("chat.views.stream.run_planned",
                   return_value=iter(_paused_events(plan))), \
                patch("chat.views.stream.MCPHub"), \
                patch("chat.views.stream.load_specs_safe", return_value=[]):
            body = self.drain_post(
                "/chat/stream",
                {"session_id": "s1", "message": "帮我做事",
                 "orchestration": "plan"})
        return self.one(select(AgentRun).where(AgentRun.session_id == "s1")), body

    def test_plan_persists_and_run_awaits_input(self):
        run, body = self._stream_to_confirm()
        self.assertEqual(run.state, "awaiting_input")
        self.assertEqual(run.checkpoint["plan"]["phase"], "confirm")
        self.assertEqual([s["id"] for s in run.checkpoint["plan"]["steps"]], ["s1"])
        self.assertEqual(run.iteration, 1)
        self.assertIn('"type": "plan"', body)
        # 主对话历史里只有用户的提问：步骤上下文不落库
        roles = [m.role for m in self.messages_of("s1")]
        self.assertEqual(roles, ["user"])

    def test_pending_flags_plan_confirmation(self):
        self._stream_to_confirm()
        run = AgentRun.resumable_for("s1")
        resp = self.client.get("/chat/runs/pending",
                               params={"session_id": "s1"}).json()["run"]
        self.assertEqual(resp["run_id"], run.run_id)
        self.assertTrue(resp["awaiting_plan"])
        # 普通的中断不带这个标记
        with chat_db.session_scope() as s:
            s.execute(update(AgentRun).where(AgentRun.run_id == run.run_id)
                      .values(checkpoint={"v": 2, "iteration": 1, "usage": {},
                                          "awaiting": None, "plan": None}))
        resp = self.client.get("/chat/runs/pending",
                               params={"session_id": "s1"}).json()["run"]
        self.assertFalse(resp["awaiting_plan"])

    def test_plain_run_is_not_marked_awaiting(self):
        with patch("chat.views.stream.run_planned", plain_planner), \
                patch("chat.views.stream.run_agent",
                      return_value=iter([{"type": "done", "content": "ok"}])), \
                patch("chat.views.stream.MCPHub"), \
                patch("chat.views.stream.load_specs_safe", return_value=[]):
            self.drain_post("/chat/stream",
                            {"session_id": "s1", "message": "嗨"})
        self.assertEqual(self.one(select(AgentRun).where(AgentRun.kind == "chat")).state,
                         "completed")


class PlanConfirmTest(ClientHarness):
    def _awaiting_run(self):
        self.seed_session("s1")
        self.seed_message("s1", "user", {"role": "user", "content": "帮我做事"})
        with chat_db.session_scope() as s:
            s.flush()   # 消息时间戳先落定（真实写入顺序）
            s.add(AgentRun(
                run_id="r1", kind="chat", session_id="s1", state="awaiting_input",
                iteration=1, usage={"total_tokens": 12},
                checkpoint={"v": 2, "iteration": 1, "usage": {"total_tokens": 12},
                            "awaiting": None, "plan": _plan()}))

    def _confirm(self, body, events=None):
        calls = []

        def planner(*args, **kwargs):
            calls.append(kwargs)
            return iter(events or [{"type": "done", "content": "做完了"}])

        with patch("chat.views.stream.run_planned", planner), \
                patch("chat.views.stream.run_agent"), \
                patch("chat.views.stream.MCPHub"), \
                patch("chat.views.runs.load_db_specs_safe", return_value=[]):
            # TestClient 的 post 会把 SSE 流整个收完：200 是流结束后的返回，
            # 400/404/409 是错误 JSON——两种形态都能从 resp 里拿到
            resp = self.client.post("/chat/runs/plan-confirm",
                                    json={"run_id": "r1", **body})
        return resp, calls

    def test_approve_executes_plan(self):
        self._awaiting_run()
        resp, calls = self._confirm({"approved": True})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(calls[0]["resume"].plan["phase"], "execute")
        run = self.one(select(AgentRun).where(AgentRun.run_id == "r1"))
        self.assertEqual(run.checkpoint["plan"]["phase"], "execute")
        self.assertEqual(run.state, "completed")
        # 确认执行：最终回答照常落库，成为这一轮的回复
        rows = self.messages_of("s1")
        self.assertEqual(
            next(m.payload["content"] for m in rows if m.role == "assistant"), "做完了")

    def test_reject_falls_back_to_plain_loop(self):
        self._awaiting_run()
        resp, calls = self._confirm({"approved": False})
        self.assertEqual(calls[0]["resume"].plan["phase"], "direct")

    def test_edited_steps_replace_plan(self):
        self._awaiting_run()
        steps = [
            {"id": "s1", "title": "改过的第一步", "detail": "换个做法", "depends_on": []},
            {"id": "s2", "title": "新增的一步", "depends_on": ["s1"]},
        ]
        resp, calls = self._confirm({"approved": True, "steps": steps})
        self.assertEqual(resp.status_code, 200)
        saved = self.one(select(AgentRun).where(AgentRun.run_id == "r1")
                         ).checkpoint["plan"]["steps"]
        self.assertEqual([s["title"] for s in saved], ["改过的第一步", "新增的一步"])
        self.assertEqual(saved[1]["depends_on"], ["s1"])

    def test_invalid_edits_are_rejected(self):
        self._awaiting_run()
        cyclic = [{"id": "s1", "title": "a", "depends_on": ["s2"]},
                  {"id": "s2", "title": "b", "depends_on": ["s1"]}]
        self.assertEqual(self._confirm({"approved": True, "steps": cyclic})[0].status_code, 400)
        self.assertEqual(self._confirm({"approved": True, "steps": []})[0].status_code, 400)
        too_many = [{"id": f"s{i}", "title": "t"} for i in range(9)]
        self.assertEqual(self._confirm({"approved": True, "steps": too_many})[0].status_code, 400)
        untitled = [{"id": "s1", "title": ""}]
        self.assertEqual(self._confirm({"approved": True, "steps": untitled})[0].status_code, 400)
        # 被拒的请求不改动计划，运行仍在等确认
        run = self.one(select(AgentRun).where(AgentRun.run_id == "r1"))
        self.assertEqual(run.state, "awaiting_input")
        self.assertEqual(run.checkpoint["plan"]["phase"], "confirm")

    def test_run_without_pending_plan_is_409(self):
        self._awaiting_run()
        with chat_db.session_scope() as s:
            s.execute(update(AgentRun).where(AgentRun.run_id == "r1")
                      .values(checkpoint={"v": 2, "iteration": 1, "usage": {},
                                          "awaiting": None, "plan": None}))
        self.assertEqual(self._confirm({"approved": True})[0].status_code, 409)

    def test_double_confirm_is_rejected(self):
        self._awaiting_run()
        self._confirm({"approved": True})
        self.assertEqual(self._confirm({"approved": True})[0].status_code, 409)

    def test_unknown_run_is_404(self):
        with patch("chat.views.stream.run_planned"), patch("chat.views.stream.run_agent"), \
                patch("chat.views.runs.load_db_specs_safe", return_value=[]):
            resp = self.client.post("/chat/runs/plan-confirm",
                                    json={"run_id": "nope", "approved": True})
        self.assertEqual(resp.status_code, 404)


class HistoryWithPlanTest(ClientHarness):
    def _turn(self, session, text, plan=None, age=0):
        with chat_db.session_scope() as s:
            message = ChatMessage(session_id=session, role="user",
                                  payload={"role": "user", "content": text})
            s.add(message)
            s.flush()
            if plan is not None:
                run = AgentRun(
                    run_id=f"run-{text}", kind="chat", session_id=session,
                    state="completed",
                    checkpoint={"v": 2, "iteration": 1, "usage": {}, "awaiting": None,
                                "plan": plan})
                s.add(run)
                s.flush()
                # 时间戳按真实顺序落定：消息先于运行（同一 flush 无先后保证）
                s.execute(update(ChatMessage).where(ChatMessage.id == message.id)
                          .values(created_at=utcnow() - timedelta(seconds=age + 2)))
                s.execute(update(AgentRun).where(AgentRun.id == run.id)
                          .values(created_at=utcnow() - timedelta(seconds=age + 1)))

    def test_plan_attached_to_its_turn(self):
        s = "s1"
        self._turn(s, "第一轮", _plan("finished"), age=20)
        self.seed_message(s, "assistant", {"role": "assistant", "content": "答一"})
        self._turn(s, "第二轮")
        resp = self.client.get("/chat/history", params={"session_id": s}).json()
        first, third = resp["messages"][0], resp["messages"][2]
        self.assertEqual(first["content"], "第一轮")
        self.assertEqual(first["plan"]["phase"], "finished")
        self.assertNotIn("plan", third, "没走规划的那一轮不带计划")
        self.assertNotIn("plan", resp["messages"][1])

    def test_payload_in_database_is_untouched(self):
        """计划只加在接口返回里：落库的 payload 多一个私有字段会被原样发给模型接口。"""
        self._turn("s1", "第一轮", _plan("finished"), age=5)
        self.client.get("/chat/history", params={"session_id": "s1"})
        stored = self.one(select(ChatMessage).where(
            ChatMessage.session_id == "s1", ChatMessage.role == "user")).payload
        self.assertEqual(stored, {"role": "user", "content": "第一轮"})

    def test_empty_plan_is_not_attached(self):
        self._turn("s1", "第一轮", {"goal": "x", "phase": "confirm", "replans": 0,
                                   "steps": []}, age=5)
        resp = self.client.get("/chat/history", params={"session_id": "s1"}).json()
        self.assertNotIn("plan", resp["messages"][0])


if __name__ == "__main__":
    unittest.main()
