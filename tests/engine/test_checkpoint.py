"""断点续跑测试：检查点事件、恢复语义、暂停-决策-续跑。

覆盖三类恢复场景（对应 run_agent 的 resume / pause_on_approval 入参）：
1. 断在流式输出中（没有未完成批次）→ 恢复后整轮重跑，检查点游标接上
2. 断在工具批次中间 → 恢复后只补跑没有结果的那几个工具（不重复执行副作用）
3. 断在审批等待 → 决策随恢复点回来（True 执行 / False 拒绝 / None 重新走确认）

迭代预算（MAX_ITERATIONS）跨中断连续也是这里重点验证的部分：
恢复不是"新的一次运行"，预算不能重置。
"""
import threading
import unittest
from unittest.mock import patch

import agent_engine.graph.react as agent_mod
from agent_engine.graph.checkpoint import ResumePoint, make_checkpoint

from tests.engine.test_react import CFG, _Chunk, _Delta, _ToolCall, _client


def _tool_round(*calls):
    return [_Chunk(_Delta(tool_calls=list(calls)))]


def _usage_chunk(content):
    chunk = _Chunk(_Delta(content=content))
    chunk.usage = type("U", (), {"prompt_tokens": 10, "completion_tokens": 5,
                                 "total_tokens": 15,
                                 "prompt_tokens_details": None})()
    return chunk


class CheckpointEventTest(unittest.TestCase):
    """每轮循环开头都要发一条 checkpoint 事件，宿主拿它落运行游标。"""

    def test_checkpoint_emitted_per_iteration(self):
        rounds = [
            _tool_round(_ToolCall(0, "c1", "calculate", '{"expression":"1+1"}')),
            [_Chunk(_Delta(content="结果是 2"))],
        ]
        with patch.object(agent_mod, "OpenAI", _client(rounds)):
            events = list(agent_mod.run_agent([{"role": "user", "content": "hi"}], CFG))
        checkpoints = [e for e in events if e["type"] == "checkpoint"]
        self.assertEqual([c["iteration"] for c in checkpoints], [1, 2])
        # 检查点形状与 make_checkpoint 一致（宿主原样落库）
        self.assertEqual(checkpoints[0]["v"], make_checkpoint(1, {})["v"])
        self.assertIsNone(checkpoints[0]["awaiting"])

    def test_usage_accumulates_across_iterations(self):
        rounds = [
            _tool_round(_ToolCall(0, "c1", "calculate", '{"expression":"1+1"}')),
            [_usage_chunk("结果是 2")],
        ]
        with patch.object(agent_mod, "OpenAI", _client(rounds)):
            events = list(agent_mod.run_agent([{"role": "user", "content": "hi"}], CFG))
        # 检查点在每轮开头发，反映的是"到此为止"的累计——第一轮是 0；
        # 累计结果在 done 事件的 usage 里（恢复时从这里接上）
        first = next(e for e in events if e["type"] == "checkpoint")
        self.assertEqual(first["usage"]["total_tokens"], 0)
        self.assertEqual(events[-1]["usage"]["total_tokens"], 15)


class ResumeBatchTest(unittest.TestCase):
    """断在工具批次中间：恢复后只补跑没有结果的那几个。"""

    def _interrupted_messages(self):
        """上次中断后由宿主重建的历史：assistant 声明了 c1/c2，只有 c1 有结果。"""
        return [
            {"role": "user", "content": "算两道题"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "calculate", "arguments": '{"expression":"1+1"}'}},
                {"id": "c2", "type": "function",
                 "function": {"name": "calculate", "arguments": '{"expression":"2+2"}'}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": "2"},
        ]

    def test_unanswered_helper(self):
        msgs = self._interrupted_messages()
        pending = agent_mod._unanswered_tool_calls(msgs)
        self.assertEqual([tc["id"] for tc in pending], ["c2"])
        self.assertEqual(pending[0]["name"], "calculate")

        # 全部有结果 / 没有 tool_calls 的正常历史：返回空
        self.assertEqual(agent_mod._unanswered_tool_calls(
            [{"role": "user", "content": "hi"},
             {"role": "assistant", "content": "答案"}]), [])
        self.assertEqual(agent_mod._unanswered_tool_calls(
            [{"role": "user", "content": "hi"},
             {"role": "assistant", "content": None, "tool_calls": [
                 {"id": "c1", "type": "function",
                  "function": {"name": "calculate", "arguments": "{}"}}]},
             {"role": "tool", "tool_call_id": "c1", "content": "x"}]), [])

    def test_resume_runs_only_missing_tool(self):
        """c1 已经执行过（结果在历史里）：恢复后绝不能重复执行它。"""
        executed = []
        rounds = [
            # 恢复后第一轮没有 LLM 调用（补批次），第二轮直接给最终回答
            [_Chunk(_Delta(content="两道题都算完了"))],
        ]

        def fake_execute(name, args):
            executed.append(name)
            return "42"

        with patch.object(agent_mod, "OpenAI", _client(rounds)), \
                patch.object(agent_mod, "execute_tool", fake_execute):
            events = list(agent_mod.run_agent(
                self._interrupted_messages(), CFG,
                resume=ResumePoint(iteration=1)))

        self.assertEqual(executed, ["calculate"], "只补跑缺失的那次调用")
        types = [e["type"] for e in events]
        self.assertEqual(types.count("tool_start"), 1, "c1 不该再执行")
        # 检查点从上次中断的轮次继续（预算不重置）
        self.assertEqual([e for e in events if e["type"] == "checkpoint"][0]["iteration"], 1)
        # 最终回到正常循环：LLM 看到补齐的历史后给出回答
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-1]["content"], "两道题都算完了")

    def test_resume_budget_continues_not_reset(self):
        """恢复后迭代预算接着数：第 10 轮恢复 + 再调一次工具就到上限。

        如果预算被重置，这里会看到 10 次 LLM 调用；正确行为是 1 次
        （第 10 轮的工具批次跑完后循环结束）。
        """
        calls = []
        rounds = [_tool_round(_ToolCall(0, "c9", "calculate", '{"expression":"3+3"}'))]

        def counting_create(self, **kwargs):
            calls.append(kwargs)
            data = rounds[min(len(calls) - 1, len(rounds) - 1)]
            return iter(data)

        Completions = type("Completions", (), {"create": counting_create})
        Client = type("Client", (), {"__init__": lambda self, *a, **k: setattr(
            self, "chat", type("Chat", (), {"completions": Completions()})())})

        with patch.object(agent_mod, "OpenAI", Client):
            events = list(agent_mod.run_agent(
                [{"role": "user", "content": "hi"}], CFG,
                resume=ResumePoint(iteration=agent_mod.MAX_ITERATIONS)))

        self.assertEqual(len(calls), 1, "预算必须从恢复点继续，不能重置")
        self.assertEqual(events[-1]["type"], "error")
        self.assertIn("迭代", events[-1]["message"])


class PauseApprovalTest(unittest.TestCase):
    """pause_on_approval：需确认的工具没有同步确认通道时，暂停整个任务。"""

    def _tool_call_round(self):
        return _tool_round(_ToolCall(0, "c1", "write_file",
                                     '{"path":"a.txt","content":"x"}'))

    def test_pause_instead_of_deny(self):
        """A2A 场景（无 approvals 协调器 + pause_on_approval）：yield paused 后结束。

        旧行为是静默拒绝；新行为把 INPUT_REQUIRED 状态真正落地——挂起的
        调用进检查点，客户端决策后续跑。
        """
        with patch.object(agent_mod, "OpenAI", _client([self._tool_call_round()])):
            events = list(agent_mod.run_agent(
                [{"role": "user", "content": "写个文件"}], CFG,
                pause_on_approval=True))

        types = [e["type"] for e in events]
        # 正常的一轮先产出 thought + assistant 消息（已落库），然后暂停
        self.assertEqual(types, ["checkpoint", "thought", "message", "paused"])
        awaiting = events[-1]["awaiting"]
        self.assertEqual(awaiting["tool_call"]["name"], "write_file")
        self.assertIsNone(awaiting["decision"], "暂停时还没有决策")
        self.assertNotIn("tool_start", types, "工具不能已经开跑")
        # 检查点里同样带上了挂起信息（宿主落库的就是这份）
        self.assertEqual(events[-1]["iteration"], 1)

    def test_resume_with_decision_true_executes(self):
        """客户端批准后恢复：挂起的工具直接执行，不再问第二次。"""
        executed = []
        messages = [
            {"role": "user", "content": "写个文件"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "write_file",
                              "arguments": '{"path":"a.txt","content":"x"}'}},
            ]},
        ]

        def fake_execute(name, args):
            executed.append(name)
            return "已写入"

        with patch.object(agent_mod, "OpenAI",
                          _client([[_Chunk(_Delta(content="写好了"))]])), \
                patch.object(agent_mod, "execute_tool", fake_execute):
            events = list(agent_mod.run_agent(
                messages, CFG, pause_on_approval=True,
                resume=ResumePoint(iteration=1, awaiting={
                    "tool_call": {"id": "c1", "name": "write_file",
                                  "arguments": '{"path":"a.txt","content":"x"}'},
                    "source": "local", "decision": True})))

        self.assertEqual(executed, ["write_file"])
        self.assertNotIn("approval_required", [e["type"] for e in events])
        self.assertEqual(events[-1]["type"], "done")

    def test_resume_with_decision_false_denies(self):
        """客户端拒绝（或改发新指令）后恢复：占位拒绝结果回传给模型。"""
        executed = []
        messages = [
            {"role": "user", "content": "写个文件"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "write_file",
                              "arguments": '{"path":"a.txt","content":"x"}'}},
            ]},
        ]

        def fake_execute(name, args):
            executed.append(name)
            return "不该执行"

        with patch.object(agent_mod, "OpenAI",
                          _client([[_Chunk(_Delta(content="好的，不写了"))]])), \
                patch.object(agent_mod, "execute_tool", fake_execute):
            events = list(agent_mod.run_agent(
                messages, CFG, pause_on_approval=True,
                resume=ResumePoint(iteration=1, awaiting={
                    "tool_call": {"id": "c1", "name": "write_file", "arguments": "{}"},
                    "source": "local", "decision": False})))

        self.assertEqual(executed, [], "被拒绝的调用不能执行")
        result = next(e for e in events if e["type"] == "tool_result")
        self.assertIn("拒绝", result["result"])
        self.assertEqual(events[-1]["type"], "done")

    def test_resume_without_decision_reasks_via_coordinator(self):
        """chat 恢复场景（decision=None + 有协调器）：重新走确认环节。

        挂起的审批重新弹给用户（approval_required + 新 token），
        决策后照常执行。
        """
        from agent_engine.approvals import ApprovalCoordinator

        coordinator = ApprovalCoordinator()
        messages = [
            {"role": "user", "content": "写个文件"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "write_file", "arguments": "{}"}},
            ]},
        ]
        executed = []

        def fake_execute(name, args):
            executed.append(name)
            return "已写入"

        # 消费生成器到 approval_required，同步决策（生成器此刻正好挂起在
        # 事件边界上，resolve 不会死锁），再继续消费到结束
        with patch.object(agent_mod, "OpenAI",
                          _client([[_Chunk(_Delta(content="写好了"))]])), \
                patch.object(agent_mod, "execute_tool", fake_execute):
            gen = agent_mod.run_agent(
                messages, CFG, approvals=coordinator, pause_on_approval=True,
                resume=ResumePoint(iteration=1, awaiting={
                    "tool_call": {"id": "c1", "name": "write_file", "arguments": "{}"},
                    "source": "local", "decision": None}))
            events = []
            for event in gen:
                events.append(event)
                if event["type"] == "approval_required":
                    self.assertTrue(coordinator.resolve(event["approval_token"], True))
            events = events + []

        self.assertEqual(executed, ["write_file"])
        self.assertEqual(events[-1]["type"], "done")


class ExtraUserMessageTest(unittest.TestCase):
    """A2A 文本续写：新指令必须等工具批次补完之后才进历史。"""

    def test_extra_message_goes_after_batch(self):
        """消息顺序：assistant(tool_calls) -> 补跑的工具结果 -> 用户新指令。

        顺序错了下一轮请求会被接口直接拒绝（400），这是引擎的职责不是宿主的。
        """
        messages = [
            {"role": "user", "content": "算一下"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "calculate", "arguments": '{"expression":"1+1"}'}},
            ]},
        ]
        extra = {"role": "user", "content": "算了，改讲个笑话"}
        rounds = [[_Chunk(_Delta(content="为什么程序员分不清万圣节和圣诞节……"))]]

        with patch.object(agent_mod, "OpenAI", _client(rounds)):
            events = list(agent_mod.run_agent(
                messages, CFG, resume=ResumePoint(iteration=1),
                extra_user_message=extra))

        # 引擎把 extra 作为 message 事件交给宿主落库
        self.assertIn(extra, [e["message"] for e in events if e["type"] == "message"])

    def test_extra_message_without_batch_appended_immediately(self):
        """断在流式输出中（无未完成批次）：新指令直接进历史，本轮就能看到。"""
        extra = {"role": "user", "content": "换个话题"}
        seen = {}

        def capture_create(self, **kwargs):
            seen["messages"] = kwargs["messages"]
            return iter([_Chunk(_Delta(content="好的"))])

        Completions = type("Completions", (), {"create": capture_create})
        Client = type("Client", (), {"__init__": lambda self, *a, **k: setattr(
            self, "chat", type("Chat", (), {"completions": Completions()})())})

        with patch.object(agent_mod, "OpenAI", Client):
            events = list(agent_mod.run_agent(
                [{"role": "user", "content": "hi"}], CFG,
                resume=ResumePoint(iteration=1), extra_user_message=extra))

        roles = [m["role"] for m in seen["messages"] if m["role"] != "system"]
        self.assertEqual(roles, ["user", "user"], "新指令在恢复第一轮就发给了模型")
        self.assertEqual(events[-1]["type"], "done")


class ResumePointTest(unittest.TestCase):
    """检查点数据结构的校验：不可信的数据宁可当没有检查点。"""

    def test_round_trip(self):
        point = ResumePoint(iteration=3, usage={"total_tokens": 99}, awaiting=None)
        data = point.to_dict()
        self.assertEqual(data["v"], 2)
        self.assertIsNone(data["plan"])
        restored = ResumePoint.from_dict(data)
        self.assertEqual(restored.iteration, 3)
        self.assertEqual(restored.usage, {"total_tokens": 99})
        self.assertIsNone(restored.awaiting)

    def test_invalid_inputs_return_none(self):
        self.assertIsNone(ResumePoint.from_dict(None))
        self.assertIsNone(ResumePoint.from_dict({}))
        self.assertIsNone(ResumePoint.from_dict({"v": 999, "iteration": 1}))
        self.assertIsNone(ResumePoint.from_dict({"v": 1}))
        self.assertIsNone(ResumePoint.from_dict({"v": 1, "iteration": 0}))
        self.assertIsNone(ResumePoint.from_dict({"v": 1, "iteration": "2"}))

    def test_v1_checkpoint_still_resumes(self):
        """规划模式加入之前落库的 v1 检查点：照常恢复，计划视为没有。"""
        point = ResumePoint.from_dict(
            {"v": 1, "iteration": 4, "usage": {"total_tokens": 7}, "awaiting": None})
        self.assertIsNotNone(point)
        self.assertEqual(point.iteration, 4)
        self.assertIsNone(point.plan)

    def test_plan_round_trip(self):
        plan = {"phase": "execute", "steps": [{"id": "s1"}]}
        restored = ResumePoint.from_dict(
            ResumePoint(iteration=2, plan=plan).to_dict())
        self.assertEqual(restored.plan, plan)
        # 计划不是合法结构时丢弃，但检查点其余部分仍可用
        restored = ResumePoint.from_dict({"v": 2, "iteration": 2, "plan": "x"})
        self.assertIsNone(restored.plan)

    def test_awaiting_validation(self):
        point = ResumePoint.from_dict({
            "v": 1, "iteration": 2,
            "awaiting": {"tool_call": {"id": "c1"}, "decision": "yes"},
        })
        self.assertEqual(point.awaiting["decision"], None, "非法决策值按'未决策'处理")

        point = ResumePoint.from_dict({
            "v": 1, "iteration": 2, "awaiting": {"decision": True},
        })
        self.assertIsNone(point.awaiting, "没有 tool_call 的挂起信息不可信")


if __name__ == "__main__":
    unittest.main()
