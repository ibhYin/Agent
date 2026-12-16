"""规划模式（plan-and-execute）测试。

两部分：
1. 引擎扩展：run_agent 的 extra_tools / terminal_tools（步骤执行器靠它们收尾）
2. 编排器 planner.run_planned：拆分判断、计划生成与校验、待确认暂停与续跑、
   顺序/并行执行、重规划及上限、取消

模型调用分两种，桩要分别应对：
- 流式（run_agent 内部）：test_react._client 的 rounds
- 不流式（判断/规划/重规划/汇总）：_ask_client 返回的 create(stream=False)
"""
import json
import re
import threading
import time
import unittest
from unittest.mock import patch

import agent_engine.graph.react as agent_mod
import agent_engine.graph.planner as planner_mod
from agent_engine.tools.registry import TOOL_REGISTRY
from agent_engine.graph.checkpoint import ResumePoint

from tests.engine.test_react import CFG, _Chunk, _Delta, _ToolCall, _client


def _tool_round(*calls, thought=None):
    content = thought
    return [_Chunk(_Delta(content=content, tool_calls=list(calls) or None))]


def _text_round(text):
    return [_Chunk(_Delta(content=text))]


def _non_stream(text):
    """不流式调用的桩：永远返回同一段文本。"""
    calls = []

    class Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            return type("R", (), {"choices": [type("C", (), {
                "message": type("M", (), {"content": text})()})()]})()

    class Client:
        def __init__(self, *a, **k):
            self.chat = type("Chat", (), {"completions": Completions()})()

    Client.calls = calls
    return Client


# ---------------------------------------------------------------------------
# 1. 引擎扩展
# ---------------------------------------------------------------------------

class ExtraToolsTest(unittest.TestCase):
    """extra_tools：调用方临时挂进来的本地工具（不进全局注册表）。"""

    def _finish_tool(self, box):
        def finish_step(status: str, summary: str = "") -> str:
            """收尾。"""
            box["status"] = status
            box["summary"] = summary
            return f"步骤已收尾：{status}"

        return finish_step

    def test_extra_tool_is_visible_and_executable(self):
        box = {}
        rounds = [
            _tool_round(_ToolCall(0, "c1", "finish_step",
                                  '{"status":"done","summary":"ok"}')),
            _text_round("不该走到这里"),
        ]
        with patch.object(agent_mod, "OpenAI", _client(rounds)):
            events = list(agent_mod.run_agent(
                [{"role": "user", "content": "hi"}], CFG,
                extra_tools={"finish_step": (self._finish_tool(box), {})}))
        self.assertEqual(box, {"status": "done", "summary": "ok"})
        self.assertEqual([e["name"] for e in events if e["type"] == "tool_start"],
                         ["finish_step"])

    def test_extra_tool_not_in_registry_without_param(self):
        """不传就没有这个工具：全局注册表不受影响。"""
        self.assertNotIn("finish_step", TOOL_REGISTRY)
        schema = agent_mod.build_tools_schema()
        self.assertNotIn("finish_step", [t["function"]["name"] for t in schema])

    def test_extra_tool_can_require_confirmation(self):
        from agent_engine.approvals import ApprovalCoordinator

        coordinator = ApprovalCoordinator()
        executed = []
        rounds = [_text_round("好")]

        def touch():
            executed.append(1)
            return "touched"

        gen = agent_mod.run_agent(
            [{"role": "user", "content": "hi"}], CFG, approvals=coordinator,
            extra_tools={"touch": (touch, {"requires_confirmation": True})})
        # 注入一次工具调用再让模型收尾
        with patch.object(agent_mod, "OpenAI", _client([
                _tool_round(_ToolCall(0, "c1", "touch", "{}")), *rounds])):
            events = []
            for event in gen:
                events.append(event)
                if event["type"] == "approval_required":
                    coordinator.resolve(event["approval_token"], False)
        self.assertEqual(executed, [], "被拒绝的额外工具不能执行")
        self.assertIn("拒绝", next(e["result"] for e in events
                                   if e["type"] == "tool_result"))


class TerminalToolsTest(unittest.TestCase):
    """terminal_tools：调了其中的工具，执行完就以它的返回值收尾。"""

    def test_terminal_tool_ends_run(self):
        def finish_step(status: str, summary: str = "") -> str:
            """收尾。"""
            return f"done:{summary}"

        rounds = [
            _tool_round(_ToolCall(0, "c1", "finish_step",
                                  '{"status":"done","summary":"写好了"}'),
                        _ToolCall(1, "c2", "calculate", '{"expression":"1+1"}')),
            _text_round("不该走到这里"),
        ]
        with patch.object(agent_mod, "OpenAI", _client(rounds)):
            events = list(agent_mod.run_agent(
                [{"role": "user", "content": "hi"}], CFG,
                extra_tools={"finish_step": (finish_step, {})},
                terminal_tools={"finish_step"}))

        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-1]["content"], "done:写好了")
        # 同批剩下的调用不执行，但要补占位结果（历史自洽）
        names = [e["name"] for e in events if e["type"] == "tool_start"]
        self.assertEqual(names, ["finish_step"])
        placeholders = [e["message"]["content"] for e in events
                        if e["type"] == "message" and e["message"]["role"] == "tool"]
        self.assertEqual(len(placeholders), 2)
        self.assertIn("未执行", placeholders[1])

    def test_terminal_tool_not_called_runs_normally(self):
        rounds = [
            _tool_round(_ToolCall(0, "c1", "calculate", '{"expression":"1+1"}')),
            _text_round("2"),
        ]
        with patch.object(agent_mod, "OpenAI", _client(rounds)):
            events = list(agent_mod.run_agent(
                [{"role": "user", "content": "hi"}], CFG,
                extra_tools={"finish_step": (lambda status: status, {})},
                terminal_tools={"finish_step"}))
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-1]["content"], "2")


# ---------------------------------------------------------------------------
# 2. 编排器
# ---------------------------------------------------------------------------

def _steps_json(*steps):
    return json.dumps({"steps": [
        {"id": s[0], "title": s[1], "detail": s[2] if len(s) > 2 else "",
         "depends_on": s[3] if len(s) > 3 else [],
         "status": s[4] if len(s) > 4 else "pending"} for s in steps]},
        ensure_ascii=False)


TWO_STEPS = _steps_json(("s1", "查甲"), ("s2", "汇总", "", ["s1"]))


def _ask_client(responses):
    """不流式调用的桩：按顺序吐出 responses（文本），并记录每次请求。"""
    state = {"i": 0, "calls": []}

    class Completions:
        def create(self, **kwargs):
            state["calls"].append(kwargs)
            text = responses[min(state["i"], len(responses) - 1)]
            state["i"] += 1
            return type("R", (), {"choices": [type("C", (), {
                "message": type("M", (), {"content": text})()})()], "usage": None})()

    class Client:
        def __init__(self, *a, **k):
            self.chat = type("Chat", (), {"completions": Completions()})()

    Client.state = state
    return Client


def _finish_call(status, summary="好", reason=""):
    return _ToolCall(0, "f1", "finish_step",
                     json.dumps({"status": status, "summary": summary, "reason": reason}))


class _StepsClient:
    """流式调用的桩：按"步骤标识"路由到各自的轮次，并记录并发数与每步收到的消息。

    script: {step_id: [round, ...]}；没写的步骤用 default。
    """

    def __init__(self, script=None, default=None, hold=0.0):
        self.script, self.default, self.hold = script or {}, default, hold
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.seen = {}
        self.order = []

    def __new__(cls, *a, **k):
        return object.__new__(cls)

    class _Completions:
        pass

    def _create(self, **kwargs):
        last = kwargs["messages"][-1]["content"]
        match = re.search(r"步骤标识 ([^\s。，]+)", last)
        step_id = match.group(1) if match else ""
        rounds = self.script.get(step_id, self.default)
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.seen.setdefault(step_id, []).append(kwargs["messages"])
            self.order.append(step_id)
        try:
            if self.hold:
                time.sleep(self.hold)
        finally:
            with self.lock:
                self.active -= 1
        return iter(rounds[min(len(self.seen[step_id]) - 1, len(rounds) - 1)])

    def __call__(self, *a, **k):
        # 每个线程各建一个客户端，但共享同一份记录
        client = type("Client", (), {})()
        client.chat = type("Chat", (), {"completions": type(
            "Completions", (), {"create": staticmethod(self._create)})()})()
        return client


class _Hub:
    """记录 connect_all 调用次数的假 MCP hub。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.connects = 0

    def connect_all(self):
        with self.lock:
            self.connects += 1
            time.sleep(0.05)
        return []

    def has(self, name):
        return False


def _planned(steps_json, phase="execute", replans=0):
    plan = json.loads(steps_json)
    return ResumePoint(iteration=1, plan={
        "goal": "做事", "phase": phase, "replans": replans, "steps": plan["steps"]})


def _run(resume=None, mode="plan", responses=(), script=None, default=None,
         hub=None, hold=0.0, cancel=None, msgs=None):
    asks = _ask_client(list(responses))
    steps = _StepsClient(script, default, hold)
    with patch.object(agent_mod, "OpenAI", steps), \
            patch.object(planner_mod, "_make_client", lambda *a: asks()):
        events = list(planner_mod.run_planned(
            msgs or [{"role": "user", "content": "帮我做点事"}], CFG, mcp_hub=hub,
            cancel=cancel, resume=resume, mode=mode))
    return events, asks.state, steps


class PlanHelpersTest(unittest.TestCase):
    def test_parse_json_tolerates_fences_and_noise(self):
        self.assertEqual(planner_mod._parse_json('```json\n{"plan": true}\n```'), {"plan": True})
        self.assertEqual(planner_mod._parse_json('好的：{"steps": []} 以上'), {"steps": []})
        self.assertIsNone(planner_mod._parse_json("没有 JSON"))
        self.assertIsNone(planner_mod._parse_json("[1,2]"))
        self.assertIsNone(planner_mod._parse_json(None))

    def test_normalize_valid(self):
        steps = planner_mod._normalize_steps([
            {"id": "s1", "title": "甲", "detail": "做甲"},
            {"id": "s2", "title": "乙", "depends_on": ["s1", "s9", "s2"]}])
        self.assertEqual([s["id"] for s in steps], ["s1", "s2"])
        self.assertEqual(steps[1]["depends_on"], ["s1"], "不存在/自身/排在后面的依赖丢掉")
        self.assertEqual(steps[0]["status"], "pending")

    def test_normalize_strict_rejects_bad_dependency(self):
        """用户改过的计划：依赖指向不存在或排在后面的步骤，判不合法而不是悄悄删掉。"""
        raw = [{"id": "s1", "title": "a", "depends_on": ["s2"]},
               {"id": "s2", "title": "b", "depends_on": ["s1"]}]
        self.assertIsNotNone(planner_mod._normalize_steps(raw))
        self.assertIsNone(planner_mod._normalize_steps(raw, strict=True))
        self.assertIsNone(planner_mod._normalize_steps(
            [{"id": "s1", "title": "a", "depends_on": ["s9"]}], strict=True))

    def test_normalize_invalid(self):
        bad = [None, [], "x", [{"title": "没有 id"}], [{"id": "s1"}],
               [{"id": "s1", "title": "a"}, {"id": "s1", "title": "b"}],
               [{"id": f"s{i}", "title": "t"} for i in range(planner_mod.MAX_PLAN_STEPS + 1)]]
        for raw in bad:
            self.assertIsNone(planner_mod._normalize_steps(raw), raw)


class ModeTest(unittest.TestCase):
    def test_mode_off_runs_plain_loop(self):
        events, asks, _ = _run(mode="off", default=[_text_round("直接回答")])
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-1]["content"], "直接回答")
        self.assertEqual(asks["calls"], [], "关闭时不做任何判断/规划调用")
        self.assertNotIn("plan", [e["type"] for e in events])

    def test_auto_without_plan_runs_plain_loop(self):
        events, asks, _ = _run(
            mode="auto", responses=['{"plan": false}'], default=[_text_round("你好")])
        self.assertEqual(len(asks["calls"]), 1, "只做一次拆分判断")
        self.assertEqual(events[-1]["content"], "你好")
        self.assertNotIn("plan", [e["type"] for e in events])

    def test_auto_triage_failure_falls_back(self):
        """判断调用出错：按普通循环继续，不把用户卡住。"""
        class Boom:
            def __new__(cls, *a, **k):
                raise RuntimeError("接口挂了")
        with patch.object(agent_mod, "OpenAI", _client([_text_round("好的")])), \
                patch.object(planner_mod, "_make_client", Boom):
            events = list(planner_mod.run_planned(
                [{"role": "user", "content": "hi"}], CFG, mode="auto"))
        self.assertEqual(events[-1]["type"], "done")

    def test_unknown_mode_treated_as_auto(self):
        events, asks, _ = _run(mode="weird", responses=['{"plan": false}'],
                               default=[_text_round("好的")])
        self.assertEqual(len(asks["calls"]), 1)


class InitialPlanTest(unittest.TestCase):
    """第一份计划：生成后立刻停下等确认。"""

    def test_plan_then_pause(self):
        events, asks, _ = _run(mode="plan", responses=[TWO_STEPS])
        types = [e["type"] for e in events]
        self.assertEqual(types, ["plan", "checkpoint", "paused"])
        self.assertEqual(events[0]["reason"], "initial")
        plan = events[0]["plan"]
        self.assertEqual(plan["phase"], "confirm")
        self.assertEqual([s["id"] for s in plan["steps"]], ["s1", "s2"])
        # 规划器不带工具
        self.assertNotIn("tools", asks["calls"][0])
        self.assertIn("calculate", asks["calls"][0]["messages"][1]["content"])
        self.assertEqual(events[-1]["plan"]["phase"], "confirm", "检查点带计划")

    def test_invalid_plan_falls_back_to_plain_loop(self):
        events, _, _ = _run(mode="plan", responses=["我不太确定"],
                            default=[_text_round("直接做了")])
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-1]["content"], "直接做了")

    def test_resume_still_confirming_repauses(self):
        events, asks, _ = _run(resume=_planned(TWO_STEPS, "confirm"))
        self.assertEqual([e["type"] for e in events], ["plan", "paused"])
        self.assertEqual(asks["calls"], [], "待确认状态下不该再调模型")

    def test_direct_phase_runs_plain_loop(self):
        events, _, steps = _run(resume=_planned(TWO_STEPS, "direct"),
                                default=[_text_round("不用计划")])
        self.assertEqual(events[0]["type"], "plan")
        self.assertEqual(events[0]["reason"], "direct")
        self.assertEqual(events[-1]["content"], "不用计划")
        self.assertEqual(steps.order, [""], "没有步骤执行器在跑")


class ExecuteTest(unittest.TestCase):
    OK = [_tool_round(_finish_call("done", "第一步做完了"))]

    def test_steps_run_in_order_and_summarize(self):
        events, asks, steps = _run(resume=_planned(TWO_STEPS), default=self.OK,
                                   responses=['{"summary": "最终回答"}'])
        types = [e["type"] for e in events]
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-1]["content"], '{"summary": "最终回答"}')
        self.assertEqual(types.count("plan"), 2, "一批跑完发一次计划更新 + 收尾一次")
        final = [e for e in events if e["type"] == "plan"][-1]["plan"]
        self.assertEqual([s["status"] for s in final["steps"]], ["done", "done"])
        self.assertEqual(final["steps"][0]["summary"], "第一步做完了")
        self.assertEqual(final["phase"], "finished")
        # s2 依赖 s1：s1 跑完才轮到 s2，且 s2 看得到 s1 的结果
        self.assertEqual(steps.order, ["s1", "s2"])
        s2_prompt = steps.seen["s2"][0][-1]["content"]
        self.assertIn("第一步做完了", s2_prompt)
        self.assertIn("步骤标识 s2", s2_prompt)

    def test_step_events_are_tagged_and_isolated(self):
        """步骤的事件带 step_id；message / text_delta 不进主流。"""
        script = {"s1": [_tool_round(_ToolCall(0, "c1", "calculate", '{"expression":"1+1"}'),
                                    thought="先算一下"),
                               _tool_round(_finish_call("done", "等于2"))]}
        events, _, _ = _run(
            resume=_planned(_steps_json(("s1", "算一下"))), script=script, responses=["答"])
        self.assertFalse([e for e in events if e["type"] == "message"])
        self.assertFalse([e for e in events if e["type"] == "text_delta"
                          and e["content"] != "答"])
        tools = [e for e in events if e["type"] == "tool_start"]
        self.assertEqual([t["name"] for t in tools], ["calculate"], "finish_step 不外发")
        self.assertEqual(tools[0]["step_id"], "s1")
        thought = next(e for e in events if e["type"] == "thought")
        self.assertFalse(thought["retract"])

    def test_parallel_steps_share_one_connection(self):
        hub = _Hub()
        three = _steps_json(("s1", "甲"), ("s2", "乙"), ("s3", "丙"))
        _run(resume=_planned(three), default=self.OK, responses=["答"],
             hub=hub, hold=0.2)
        self.assertEqual(hub.connects, 1, "三个并行步骤共用同一批 MCP 连接")

    def test_parallel_steps_really_run_together(self):
        three = _steps_json(("s1", "甲"), ("s2", "乙"), ("s3", "丙"))
        _, _, steps = _run(resume=_planned(three), default=self.OK, responses=["答"],
                           hold=0.2)
        self.assertGreaterEqual(steps.max_active, 2)
        self.assertLessEqual(steps.max_active, planner_mod.MAX_PARALLEL_STEPS)

    def test_text_answer_without_finish_counts_as_done(self):
        events, _, _ = _run(resume=_planned(_steps_json(("s1", "甲"))),
                            default=[_text_round("这是第一步的结果")], responses=["答"])
        final = [e for e in events if e["type"] == "plan"][-1]["plan"]
        self.assertEqual(final["steps"][0]["status"], "done")
        self.assertEqual(final["steps"][0]["summary"], "这是第一步的结果")

    def test_resume_resets_interrupted_step(self):
        plan = json.loads(_steps_json(("s1", "甲"), ("s2", "乙", "", ["s1"], "done")))
        plan["steps"][0]["status"] = "running"
        events, _, steps = _run(resume=ResumePoint(iteration=1, plan={
            "goal": "做事", "phase": "execute", "replans": 0, "steps": plan["steps"]}),
            default=self.OK, responses=["答"])
        self.assertEqual(steps.order, ["s1"], "已完成的 s2 不重跑，中断的 s1 重跑")
        self.assertTrue([e for e in events if e["type"] == "plan"][-1]["plan"]["steps"][0]["rerun"])

    def test_cancel_during_step(self):
        cancel = agent_mod.CancelToken()
        asks = _ask_client(["答"])

        def create(**kwargs):
            cancel.set()
            return iter(self.OK)
        steps = _StepsClient()
        steps._create = create
        with patch.object(agent_mod, "OpenAI", steps), \
                patch.object(planner_mod, "_make_client", lambda *a: asks()):
            events = list(planner_mod.run_planned(
                [{"role": "user", "content": "x"}], CFG, cancel=cancel,
                resume=_planned(_steps_json(("s1", "甲")))))
        self.assertEqual(events[-1]["type"], "cancelled")
        self.assertNotIn("error", [e["type"] for e in events])


class ReplanTest(unittest.TestCase):
    def test_blocked_step_triggers_replan(self):
        script = {"s1": [_tool_round(_finish_call("blocked", "", "文件不存在"))],
                  "s9": [_tool_round(_finish_call("done", "换个办法做成了"))],
                  "s2": [_tool_round(_finish_call("done", "汇总好了"))]}
        new_plan = _steps_json(("s9", "改查乙"), ("s2", "汇总", "", ["s9"]))
        events, asks, steps = _run(
            resume=_planned(_steps_json(("s1", "查甲"), ("s2", "汇总", "", ["s1"], "done"))),
            script=script, responses=[new_plan, "最终回答"])
        reasons = [e["reason"] for e in events if e["type"] == "plan"]
        # 新计划里只有 s9 要跑（s2 早已完成，原样保留）
        self.assertEqual(reasons, ["replan", "step_update"])
        replanned = next(e for e in events if e["type"] == "plan")["plan"]
        self.assertEqual(replanned["replans"], 1)
        by_id = {s["id"]: s for s in replanned["steps"]}
        self.assertEqual(by_id["s1"]["status"], "skipped", "被换掉的旧步骤标成跳过")
        self.assertEqual(by_id["s9"]["status"], "pending")
        # 重规划请求里带着执行者给的理由
        self.assertIn("文件不存在", asks["calls"][0]["messages"][1]["content"])
        self.assertEqual(events[-1]["type"], "done")
        final = {s["id"]: s["status"] for s in [e for e in events if e["type"] == "plan"][-1]["plan"]["steps"]}
        self.assertEqual(final, {"s1": "skipped", "s9": "done", "s2": "done"})

    def test_replan_limit_reports_completed_steps(self):
        script = {"s1": [_tool_round(_finish_call("replan", "", "方向不对"))]}
        events, asks, _ = _run(
            resume=_planned(_steps_json(("s1", "查甲"))), script=script,
            responses=[_steps_json(("s1", "查甲"))] * 10)
        self.assertEqual(events[-1]["type"], "error")
        self.assertIn("上限", events[-1]["message"])
        self.assertIn("步骤 s1", events[-1]["message"])
        self.assertEqual(len(asks["calls"]), planner_mod.MAX_REPLANS,
                         "成功重规划到上限后不再调模型")

    def test_unparseable_replan_stops(self):
        script = {"s1": [_tool_round(_finish_call("blocked", "", "做不到"))]}
        events, _, _ = _run(resume=_planned(_steps_json(("s1", "查甲"))),
                            script=script, responses=["不知道怎么改"])
        self.assertEqual(events[-1]["type"], "error")
        self.assertIn("做不到", events[-1]["message"])

    def test_unreachable_steps_are_skipped(self):
        """依赖的步骤没完成：该步骤走不到，标成跳过并在汇总里说明，不会空转。"""
        raw = json.loads(_steps_json(("s1", "查甲"), ("s2", "汇总", "", ["s1"])))
        raw["steps"][0]["status"] = "skipped"
        events, _, steps = _run(resume=ResumePoint(iteration=1, plan={
            "goal": "做事", "phase": "execute", "replans": 0, "steps": raw["steps"]}),
            default=[_text_round("不该跑到")], responses=["答"])
        self.assertEqual(steps.order, [], "走不到的步骤不执行")
        final = [e for e in events if e["type"] == "plan"][-1]["plan"]
        self.assertEqual([s["status"] for s in final["steps"]], ["skipped", "skipped"])
        self.assertEqual(final["phase"], "finished")
        self.assertEqual(events[-1]["type"], "done")

    def test_summary_failure_uses_step_results(self):
        class Boom:
            def __new__(cls, *a, **k):
                raise RuntimeError("接口挂了")
        with patch.object(agent_mod, "OpenAI", _StepsClient(default=[
                _tool_round(_finish_call("done", "第一步做完了"))])), \
                patch.object(planner_mod, "_make_client", Boom):
            events = list(planner_mod.run_planned(
                [{"role": "user", "content": "x"}], CFG,
                resume=_planned(_steps_json(("s1", "甲")))))
        self.assertEqual(events[-1]["type"], "done")
        self.assertIn("第一步做完了", events[-1]["content"])


class StepThreadLogContextTest(unittest.TestCase):
    def test_step_threads_inherit_correlation_ids(self):
        """步骤线程要拿到宿主设在当前线程的关联 ID；按值传递，并行时互不干扰。"""
        from glassbox.logging_kit import _CONTEXT_VARS, update_log_context
        update_log_context(session_id="sess-1", run_id="run-1")
        self.addCleanup(update_log_context, session_id="", run_id="")
        ids = planner_mod._log_context_snapshot()
        self.assertEqual(ids["session_id"], "sess-1")
        seen = {}

        def in_thread():
            seen["before"] = _CONTEXT_VARS["session_id"].get()
            planner_mod._restore_log_context(ids)
            seen["after"] = (_CONTEXT_VARS["session_id"].get(), _CONTEXT_VARS["run_id"].get())

        thread = threading.Thread(target=in_thread)
        thread.start()
        thread.join(timeout=5)
        self.assertEqual(seen, {"before": "", "after": ("sess-1", "run-1")})


class PlanLoggingTest(unittest.TestCase):
    def test_logs_carry_metadata_only(self):
        secret = "这是一段绝不能进日志的计划正文"
        with self.assertLogs("agent_engine.graph.planner", level="INFO") as captured:
            _run(resume=_planned(_steps_json(("s1", secret))), default=[
                _tool_round(_finish_call("done", "机密结果"))], responses=["答"])
        joined = "\n".join(captured.output)
        names = {getattr(r, "event", "") for r in captured.records}
        self.assertIn("plan_step_start", names)
        self.assertIn("plan_step_done", names)
        self.assertNotIn(secret, joined)
        self.assertNotIn("机密结果", joined)


if __name__ == "__main__":
    unittest.main()
