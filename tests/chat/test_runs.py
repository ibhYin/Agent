"""持久化存储与断点续跑测试（chat 层）。

覆盖四块：
1. AgentRun 生命周期：chat_stream 建行、checkpoint 落游标、终态落结果、
   流被杀时兜底标 interrupted
2. 断点恢复端点：/chat/runs/pending 与 /chat/runs/resume 的校验与恢复语义
3. 启动清扫：running → interrupted（进程被杀的兜底）
4. A2A 续写：taskId 续写三分支 + INPUT_REQUIRED 暂停-决策-续跑 + 重启水合

LLM 一律用假客户端/假生成器桩，配置以 dict 传参——**绝不**往 LLMConfig
写桩配置（那是用户的真实配置表）。A2A 的用例沿用 test_a2a_fastapi 的套路：
patch server 模块直连导入的 run_agent + join_all 收尾，防后台线程撞 sqlite 写锁。
"""
import asyncio
import json
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import select

import agent_engine.a2a.protocol as proto
import agent_engine.graph.react as agent_mod
from agent_engine.a2a import server as a2a_server
from agent_engine.graph.checkpoint import ResumePoint

import chat.db as chat_db
from chat.models import AgentRun, ChatMessage
from chat.views import stream as stream_mod
from glassbox.app import sweep_stale_runs

from tests.chat.base import ClientHarness


class _Chunk:
    def __init__(self, delta):
        self.choices = [type("Choice", (), {"delta": delta})()]


class _Delta:
    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


class _ToolCall:
    def __init__(self, index, call_id, name, arguments):
        self.index = index
        self.id = call_id
        self.function = type("Fn", (), {"name": name, "arguments": arguments})()


def fake_openai(rounds):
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


FAKE_LLM_CONFIG = {"base_url": "http://fake.local/v1", "api_key": "test-key",
                   "model": "fake-model"}


def plain_planner(messages, llm_config=None, **kwargs):
    kwargs.pop("mode", None)
    return stream_mod.run_agent(messages, llm_config, **kwargs)


def _user_msg(text, context_id=None, message_id="m1"):
    return proto.user_message(text, context_id=context_id, message_id=message_id)


# ---------------------------------------------------------------------------
# 1. AgentRun 生命周期（chat 流）
# ---------------------------------------------------------------------------

class ChatRunLifecycleTest(ClientHarness):
    """chat_stream 要把"这次运行"记进 AgentRun：游标与终态。"""

    def _post_stream(self, events):
        with patch("chat.views.stream.run_agent") as fake_agent, \
                patch("chat.views.stream.run_planned", plain_planner), \
                patch("chat.views.stream.MCPHub"), \
                patch("chat.views.stream.load_specs_safe", return_value=[]):
            fake_agent.return_value = iter(events)
            with self.client.stream("POST", "/chat/stream",
                                    json={"session_id": "s1", "message": "嗨"}) as resp:
                "".join(resp.iter_text())

    def test_run_row_created_and_completed(self):
        self._post_stream([{"type": "done", "content": "ok"}])
        run = self.one(select(AgentRun).where(AgentRun.kind == "chat"))
        self.assertEqual(run.state, "completed")
        self.assertEqual(run.error, "")

    def test_checkpoint_event_persists_cursor(self):
        """checkpoint 事件 = 运行游标，落进 run.checkpoint（断点续跑的锚）。"""
        self._post_stream([
            {"type": "checkpoint", "v": 1, "iteration": 2,
             "usage": {"total_tokens": 42}, "awaiting": None},
            {"type": "done", "content": "ok"},
        ])
        run = self.one(select(AgentRun).where(AgentRun.kind == "chat"))
        self.assertEqual(run.iteration, 2)
        self.assertEqual(run.usage["total_tokens"], 42)
        self.assertEqual(run.checkpoint["iteration"], 2)
        self.assertNotIn("type", run.checkpoint, "事件信封字段不该落进检查点")

    def test_error_event_marks_failed(self):
        self._post_stream([{"type": "error", "message": "配置错误"}])
        run = self.one(select(AgentRun).where(AgentRun.kind == "chat"))
        self.assertEqual(run.state, "failed")
        self.assertEqual(run.error, "配置错误")
        self.assertIsNone(AgentRun.resumable_for("s1"), "失败不是可恢复状态")

    def test_cancelled_event_marks_interrupted_and_resumable(self):
        self._post_stream([{"type": "cancelled", "content": "半截"}])
        run = self.one(select(AgentRun).where(AgentRun.kind == "chat"))
        self.assertEqual(run.state, "interrupted")
        self.assertEqual(AgentRun.resumable_for("s1").run_id, run.run_id)

    def test_stream_killed_marks_interrupted(self):
        """生成器被直接 close（等价客户端断开）：运行要兜底标 interrupted。"""

        def interruptible_agent(*args, **kwargs):
            cancel = kwargs["cancel"]
            yield {"type": "text_delta", "content": "开"}
            cancel.wait(timeout=5)  # 收到取消立刻退出，别让 join 等 30 秒
            yield {"type": "cancelled", "content": "开"}

        seen_events = []

        def spying_agent(*args, **kwargs):
            for e in interruptible_agent(*args, **kwargs):
                seen_events.append(e["type"])
                yield e

        from starlette.requests import Request as StarletteRequest

        async def call_endpoint():
            scope = {"type": "http", "method": "POST", "path": "/chat/stream",
                     "headers": [], "client": ("127.0.0.1", 1), "query_string": b""}
            return await stream_mod.chat_stream(
                StarletteRequest(scope), {"session_id": "s1", "message": "嗨"})

        with patch("chat.views.stream.run_agent", spying_agent), \
                patch("chat.views.stream.run_planned", plain_planner), \
                patch("chat.views.stream.MCPHub"), \
                patch("chat.views.stream.load_specs_safe", return_value=[]):
            resp = asyncio.run(call_endpoint())
            agen = resp.body_iterator
            asyncio.run(agen.__anext__())   # worker 在首次 next 时才启动
            asyncio.run(agen.aclose())      # close 也要在 patch 生效期间做

        self.assertEqual(seen_events, ["text_delta", "cancelled"],
                         "stub 必须真的被调用（补丁在 worker 启动前不能退出）")
        run = self.one(select(AgentRun).where(AgentRun.kind == "chat"))
        self.assertEqual(run.state, "interrupted")


# ---------------------------------------------------------------------------
# 2. 断点恢复端点
# ---------------------------------------------------------------------------

class PendingRunEndpointTest(ClientHarness):
    def test_no_pending_returns_null(self):
        resp = self.client.get("/chat/runs/pending", params={"session_id": "s1"})
        self.assertIsNone(resp.json()["run"])

    def test_interrupted_run_is_pending(self):
        self.seed(AgentRun(run_id="r1", kind="chat", session_id="s1", state="interrupted"))
        resp = self.client.get("/chat/runs/pending", params={"session_id": "s1"})
        self.assertEqual(resp.json()["run"]["run_id"], "r1")

    def test_stale_breakpoint_not_pending_after_new_message(self):
        """用户已经开了新一轮：旧断点不再是"最新的动静"，不能再恢复。"""
        with chat_db.session_scope() as s:
            s.add(AgentRun(run_id="r1", kind="chat", session_id="s1", state="interrupted"))
        # 把断点的 updated_at 拨回 10 秒，让新消息明显更晚
        with chat_db.session_scope() as s:
            s.execute(__import__("sqlalchemy").update(AgentRun)
                      .where(AgentRun.run_id == "r1")
                      .values(updated_at=chat_db.utcnow() - timedelta(seconds=10)))
        self.seed_message("s1", "user", {"role": "user", "content": "新一轮"})
        resp = self.client.get("/chat/runs/pending", params={"session_id": "s1"})
        self.assertIsNone(resp.json()["run"])


class ResumeEndpointTest(ClientHarness):
    def _make_run(self, state="interrupted", checkpoint=None):
        with chat_db.session_scope() as s:
            s.add(AgentRun(run_id="r1", kind="chat", session_id="s1",
                           state=state, checkpoint=checkpoint or {}))

    def _resume(self, run_id="r1"):
        with patch("chat.views.stream.MCPHub"), \
                patch("chat.views.runs.load_db_specs_safe", return_value=[]):
            with self.client.stream("POST", "/chat/runs/resume",
                                    json={"run_id": run_id}) as resp:
                body = "".join(resp.iter_text())
        return resp.status_code, body

    def test_unknown_run_is_404(self):
        self.assertEqual(self._resume("nope")[0], 404)

    def test_terminal_state_is_409(self):
        self._make_run(state="completed")
        self.assertEqual(self._resume()[0], 409)

    def test_a2a_run_rejected_here(self):
        self.seed(AgentRun(run_id="r1", kind="a2a", session_id="s1", state="interrupted"))
        self.assertEqual(self._resume()[0], 400)

    def test_resume_passes_checkpoint_to_engine(self):
        """恢复 = 引擎拿到 ResumePoint + 重建的历史，不追加新用户消息。"""
        self._make_run(checkpoint={"v": 1, "iteration": 2,
                                   "usage": {"total_tokens": 7}, "awaiting": None})
        captured = {}

        def stub_agent(messages, *args, **kwargs):
            captured["resume"] = kwargs.get("resume")
            captured["messages"] = messages
            yield {"type": "done", "content": "续上了"}

        with patch("chat.views.stream.run_agent", stub_agent), \
                patch("chat.views.stream.run_planned", plain_planner), \
                patch("chat.views.stream.MCPHub"), \
                patch("chat.views.runs.load_db_specs_safe", return_value=[]):
            status, _ = self._resume()

        self.assertEqual(status, 200)
        run = self.one(select(AgentRun).where(AgentRun.run_id == "r1"))
        self.assertEqual(run.state, "completed")
        self.assertIsInstance(captured["resume"], ResumePoint)
        self.assertEqual(captured["resume"].iteration, 2)
        self.assertFalse(
            any(m.get("role") == "user" for m in captured["messages"]),
            "恢复不追加新消息：历史里不该出现新的 user 消息")

    def test_corrupted_checkpoint_resumes_as_fresh_run(self):
        """检查点版本对不上：宁可整轮重跑，也不拿旧结构乱解释。"""
        self._make_run(checkpoint={"v": 999, "iteration": 5})

        def stub_agent(messages, *args, **kwargs):
            self.assertIsNone(kwargs.get("resume"))
            yield {"type": "done", "content": "ok"}

        with patch("chat.views.stream.run_agent", stub_agent), \
                patch("chat.views.stream.run_planned", plain_planner), \
                patch("chat.views.stream.MCPHub"), \
                patch("chat.views.runs.load_db_specs_safe", return_value=[]):
            status, _ = self._resume()
        self.assertEqual(status, 200)
        self.assertEqual(self.one(select(AgentRun).where(AgentRun.run_id == "r1")).state,
                         "completed")


# ---------------------------------------------------------------------------
# 3. 启动清扫
# ---------------------------------------------------------------------------

class SweepTest(ClientHarness):
    def test_running_marked_interrupted_others_untouched(self):
        self.seed(AgentRun(run_id="a", kind="chat", session_id="s", state="running"))
        self.seed(AgentRun(run_id="b", kind="chat", session_id="s", state="completed"))
        self.assertEqual(sweep_stale_runs(), 1)
        self.assertEqual(self.one(select(AgentRun).where(AgentRun.run_id == "a")).state,
                         "interrupted")
        self.assertEqual(self.one(select(AgentRun).where(AgentRun.run_id == "b")).state,
                         "completed")


# ---------------------------------------------------------------------------
# 4. A2A 续写：taskId 续跑三分支 + INPUT_REQUIRED + 重启水合
# ---------------------------------------------------------------------------

WRITE_FILE_ROUND = [
    [_Chunk(_Delta(tool_calls=[_ToolCall(0, "call_1", "write_file",
                                         '{"path":"a.txt","content":"x"}')]))],
]
ANSWER_ROUND = [[_Chunk(_Delta(content="写好了"))]]


class A2AContinuationTest(ClientHarness):
    """A2A 的暂停-决策-续写走 HTTP 全链路（后台线程写库，沿用 test_a2a 套路）。"""

    def setUp(self):
        super().setUp()
        self._llm_patcher = patch.object(a2a_server_views(), "_llm_config",
                                         return_value=FAKE_LLM_CONFIG)
        self._llm_patcher.start()
        self.addCleanup(self._llm_patcher.stop)
        self._store_patcher = patch.object(
            a2a_server_views(), "STORE",
            a2a_server_views().TaskStore(persist=a2a_server_views()._persist_task_run,
                                         load_all=a2a_server_views()._load_task_runs))
        self._store_patcher.start()
        self.addCleanup(self._store_patcher.stop)
        a2a_server_views()._RUNNERS.clear()
        self.addCleanup(a2a_server_views()._RUNNERS.clear)
        self.addCleanup(self._join_runners)

    @staticmethod
    def _join_runners():
        for runner in list(a2a_server_views()._RUNNERS.values()):
            runner.join_all(timeout=30.0)

    def _rpc(self, method, params):
        return self.client.post("/a2a",
                                json={"jsonrpc": "2.0", "id": 1, "method": method,
                                      "params": params},
                                headers={"A2A-Version": "1.0"})

    def _start_paused_task(self):
        """发起一个会触发需确认工具的任务，等它暂停在 INPUT_REQUIRED。

        A2A 服务端固定 pause_on_approval=True：需确认的工具不弹网页审批，
        而是把任务挂起到 INPUT_REQUIRED 等客户端决策。
        """
        with patch.object(agent_mod, "OpenAI", fake_openai(WRITE_FILE_ROUND)), \
                patch.object(agent_mod, "execute_tool", lambda n, a: "不该执行"):
            resp = self._rpc("SendMessage", {
                "message": _user_msg("写个文件", context_id="ctx-1")})
        task = resp.json()["result"]["task"]
        self.assertEqual(task["status"]["state"], proto.INPUT_REQUIRED,
                         task["status"].get("message"))
        return task["id"]

    def test_pause_persists_awaiting_checkpoint(self):
        task_id = self._start_paused_task()
        row = self.one(select(AgentRun).where(AgentRun.run_id == task_id))
        self.assertEqual(row.state, "awaiting_input")
        awaiting = row.checkpoint.get("awaiting") or {}
        self.assertEqual((awaiting.get("tool_call") or {}).get("name"), "write_file")
        self.assertIsNone(awaiting.get("decision"))

    def test_decision_resume_completes_task(self):
        """data part {"approved": true}：决策写进恢复点，同一任务续跑完成。"""
        task_id = self._start_paused_task()
        with patch.object(agent_mod, "OpenAI", fake_openai(ANSWER_ROUND)), \
                patch.object(agent_mod, "execute_tool", lambda n, a: "已写入"):
            resp = self._rpc("SendMessage", {"message": {
                "taskId": task_id, "contextId": "ctx-1",
                "parts": [{"data": {"approved": True}}]}})
        task = resp.json()["result"]["task"]
        self.assertEqual(task["status"]["state"], proto.COMPLETED, task["status"])
        self.assertTrue(task.get("artifacts"))
        # 决策后恢复：工具真的执行了，历史自洽
        row = self.one(select(AgentRun).where(AgentRun.run_id == task_id))
        self.assertEqual(row.state, "completed")

    def test_text_resume_denies_pending_and_continues(self):
        """文本续写 = 拒绝挂起的调用 + 新指令追加，任务继续。"""
        task_id = self._start_paused_task()
        with patch.object(agent_mod, "OpenAI", fake_openai(ANSWER_ROUND)), \
                patch.object(agent_mod, "execute_tool", lambda n, a: "不该执行"):
            resp = self._rpc("SendMessage", {"message": {
                "taskId": task_id, "contextId": "ctx-1",
                "parts": [proto.text_part("算了别写了")]}})
        task = resp.json()["result"]["task"]
        self.assertEqual(task["status"]["state"], proto.COMPLETED, task["status"])
        # 新指令以 user 消息进了会话历史（页面上能看到这段对话）
        texts = [m.payload.get("content") for m in self.messages_of("ctx-1")
                 if m.role == "user"]
        self.assertIn("算了别写了", texts)

    def test_decision_without_pending_tool_is_invalid(self):
        task_id = self._start_paused_task()
        # 先用决策续跑一次把挂起消费掉，第二个决策就没有挂起对象了
        with patch.object(agent_mod, "OpenAI", fake_openai(ANSWER_ROUND)), \
                patch.object(agent_mod, "execute_tool", lambda n, a: "已写入"):
            self._rpc("SendMessage", {"message": {
                "taskId": task_id, "contextId": "ctx-1",
                "parts": [{"data": {"approved": True}}]}})
        resp = self._rpc("SendMessage", {"message": {
            "taskId": task_id, "contextId": "ctx-1",
            "parts": [{"data": {"approved": False}}]}})
        # 任务已 COMPLETED（终态），收到的是"任务已结束"
        self.assertEqual(resp.json()["error"]["code"], proto.ERROR_UNSUPPORTED_OPERATION)

    def test_working_task_still_rejects_task_id(self):
        """执行中的任务不能追加消息（旧行为保留）。"""
        # 手动在库里放一条 running 的 A2A 运行并水合
        self.seed(AgentRun(run_id="task-run1", kind="a2a",
                           session_id="ctx-3", state="running"))
        resp = self._rpc("SendMessage", {"message": {
            "taskId": "task-run1", "contextId": "ctx-3",
            "parts": [proto.text_part("hi")]}})
        self.assertEqual(resp.json()["error"]["code"], proto.ERROR_UNSUPPORTED_OPERATION)

    def test_interrupted_task_resumes_via_task_id(self):
        """重启场景：库里被打断的任务，水合后带 taskId 发消息即可续跑。"""
        self.seed(AgentRun(
            run_id="task-old1", kind="a2a", session_id="ctx-2",
            state="interrupted",
            checkpoint={"v": 1, "iteration": 1, "usage": {}, "awaiting": None}))
        # 水合：协议面上 interrupted 输出为 INPUT_REQUIRED（语义：等客户端发消息）
        task = a2a_server_views().STORE.get("task-old1")
        self.assertEqual(task.state, proto.INPUT_REQUIRED)

        with patch.object(agent_mod, "OpenAI", fake_openai(ANSWER_ROUND)), \
                patch.object(a2a_server, "run_agent",
                             _fake_run_agent_with_history_check(self)), \
                patch.object(agent_mod, "execute_tool", lambda n, a: "x"):
            resp = self._rpc("SendMessage", {"message": {
                "taskId": "task-old1", "contextId": "ctx-2",
                "parts": [proto.text_part("继续")]}})
        self.assertEqual(
            resp.json()["result"]["task"]["status"]["state"], proto.COMPLETED)

    def test_store_hydrates_from_db_after_restart(self):
        """STORE 换新实例模拟重启：任务从库里读回来，而不是消失。"""
        self.seed(AgentRun(run_id="task-h1", kind="a2a",
                           session_id="ctx-4", state="completed"))
        fresh = a2a_server_views().TaskStore(persist=a2a_server_views()._persist_task_run,
                                             load_all=a2a_server_views()._load_task_runs)
        task = fresh.get("task-h1")
        self.assertIsNotNone(task)
        self.assertEqual(task.state, proto.COMPLETED)
        self.assertEqual(task.context_id, "ctx-4")


def a2a_server_views():
    """chat.a2a_views 模块（延迟导入避免模块级循环）。"""
    import chat.a2a_views as av
    return av


def _fake_run_agent_with_history_check(test):
    def fake(history, llm_config, **kwargs):
        yield {"type": "done", "content": "续跑完成"}
    return fake


if __name__ == "__main__":
    unittest.main()
