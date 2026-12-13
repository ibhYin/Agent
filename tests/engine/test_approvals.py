"""工具调用确认（host-mediated consent）的测试。

覆盖四条路径：
1. 批准：approval_required 阻塞，/chat/approve 侧 resolve(True) 唤醒，工具执行
2. 拒绝：resolve(False) 唤醒，"已拒绝"作为工具结果回传，工具不执行
3. 超时：没人决策按拒绝处理，且 token 从待确认表摘除
4. 无确认通道：run_agent 不传 approvals 时需确认工具自动拒绝（安全默认）

以及本地工具的 requires_confirmation 标记本身。
"""
import json
import threading
import unittest
from unittest.mock import patch

import agent_engine.graph.react as agent_mod
from agent_engine.approvals import ApprovalCoordinator
from agent_engine.tools.registry import TOOL_REGISTRY, requires_confirmation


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


def _client(rounds):
    """可控多轮假客户端（与 tests/engine/test_react.py 同款）。"""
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

# 两轮脚本：第一轮请求 write_file（需确认），第二轮给最终回答
WRITE_ROUNDS = [
    [_Chunk(_Delta(content="我来写入文件。",
                   tool_calls=[_ToolCall(0, "c1", "write_file",
                                         '{"path":"ok.txt","content":"hi"}')]))],
    [_Chunk(_Delta(content="已写入。"))],
]

APPROVAL_EVENT = "approval_required"
DONE_EVENT = "approval_done"


def _consume_and_approve(rounds, approve, coordinator, delay=0.05):
    """跑 run_agent，事件里出现 approval_required 时在另一线程触发决策。

    approve(token) 是决策回调（True/False/抛异常模拟超时不决策）。
    返回 (事件列表, 决策线程)。延迟一点再决策，确保 run_agent 真的阻塞过。
    """
    events = []
    decided = threading.Event()

    def decider():
        approval = next(e for e in events if e["type"] == APPROVAL_EVENT)
        if approve is not None:
            coordinator.resolve(approval["approval_token"], approve)
        decided.set()

    def consume():
        with patch.object(agent_mod, "OpenAI", _client(rounds)):
            for event in agent_mod.run_agent(
                [{"role": "user", "content": "写个文件"}], CFG,
                approvals=coordinator,
            ):
                events.append(event)
                if event["type"] == APPROVAL_EVENT:
                    # 让 run_agent 先进入阻塞，再从旁边唤醒它
                    threading.Timer(delay, decider).start()

    thread = threading.Thread(target=consume)
    thread.start()
    thread.join(timeout=10)
    decided.wait(timeout=5)
    return events


class ToolFlagTest(unittest.TestCase):
    def test_write_file_needs_confirmation(self):
        self.assertTrue(requires_confirmation("write_file"))

    def test_readonly_tools_do_not(self):
        self.assertFalse(requires_confirmation("calculate"))
        self.assertFalse(requires_confirmation("read_file"))
        self.assertFalse(requires_confirmation("get_current_time"))

    def test_unknown_tool_returns_false(self):
        self.assertFalse(requires_confirmation("nope"))

    def test_registry_still_executes(self):
        func, meta = TOOL_REGISTRY["calculate"]
        self.assertEqual(str(func(expression="2*3")), "6")


class CoordinatorTest(unittest.TestCase):
    def test_begin_then_resolve_true(self):
        c = ApprovalCoordinator()
        approval = c.begin("write_file", "{}", "local")
        self.assertIsNotNone(approval.token)
        self.assertTrue(c.resolve(approval.token, True))
        after = c.wait(approval)
        self.assertIs(after.decision, True)

    def test_resolve_false(self):
        c = ApprovalCoordinator()
        approval = c.begin("write_file", "{}", "local")
        c.resolve(approval.token, False)
        self.assertIs(c.wait(approval).decision, False)

    def test_resolve_unknown_token(self):
        c = ApprovalCoordinator()
        self.assertFalse(c.resolve("ghost", True))

    def test_timeout_counts_as_rejection_and_drops_token(self):
        c = ApprovalCoordinator(timeout=0.1)
        approval = c.begin("write_file", "{}", "local")
        after = c.wait(approval)
        self.assertIsNone(after.decision)  # 超时：按拒绝（非 True）处理
        self.assertFalse(c.resolve(approval.token, True))  # token 已摘除

    def test_discard_wakes_waiter(self):
        c = ApprovalCoordinator(timeout=30)
        approval = c.begin("write_file", "{}", "local")
        result = {}

        def wait():
            result["decision"] = c.wait(approval).decision

        t = threading.Thread(target=wait, daemon=True)
        t.start()
        c.discard()
        t.join(timeout=5)
        self.assertIsNone(result["decision"])  # 被丢弃：按拒绝走完，不挂住


class RunAgentApprovalTest(unittest.TestCase):
    def test_approved_tool_executes(self):
        c = ApprovalCoordinator()
        events = _consume_and_approve(WRITE_ROUNDS, True, c)
        types = [e["type"] for e in events]

        self.assertIn(APPROVAL_EVENT, types)
        self.assertIn(DONE_EVENT, types)
        self.assertIn("tool_start", types)  # 批准后真正执行了
        tool_result = next(e for e in events if e["type"] == "tool_result")
        self.assertIn("已写入", tool_result["result"])
        self.assertEqual(events[-1]["type"], "done")

        # 顺序：approval_required -> approval_done -> tool_start
        self.assertLess(types.index(APPROVAL_EVENT), types.index(DONE_EVENT))
        self.assertLess(types.index(DONE_EVENT), types.index("tool_start"))

        # 落库的 tool 消息就是真实结果，历史自洽
        tool_msg = next(e for e in events
                        if e["type"] == "message" and e["message"]["role"] == "tool")
        self.assertIn("已写入", tool_msg["message"]["content"])

    def test_rejected_tool_not_executed(self):
        c = ApprovalCoordinator()
        events = _consume_and_approve(WRITE_ROUNDS, False, c)
        types = [e["type"] for e in events]

        self.assertIn(APPROVAL_EVENT, types)
        self.assertIn(DONE_EVENT, types)
        done = next(e for e in events if e["type"] == DONE_EVENT)
        self.assertFalse(done["approved"])

        # 没有真实执行：tool_result 是拒绝说明，不是"已写入"
        tool_result = next(e for e in events if e["type"] == "tool_result")
        self.assertIn("拒绝", tool_result["result"])
        self.assertNotIn("tool_start", types)

        # 回答仍然收尾：拒绝只是结果，不是崩溃
        self.assertEqual(events[-1]["type"], "done")

    def test_no_coordinator_rejects_confirmed_tool(self):
        """不传 approvals：需确认工具直接拒绝，绝不执行。

        前端仍会收到 tool_start + 拒绝结果的 tool_result（右栏可见"发生了
        什么、为什么没执行"），但不会有 approval_required，也不会真执行。
        """
        with patch.object(agent_mod, "OpenAI", _client(WRITE_ROUNDS)):
            events = list(agent_mod.run_agent(
                [{"role": "user", "content": "写个文件"}], CFG))
        types = [e["type"] for e in events]
        self.assertNotIn(APPROVAL_EVENT, types)
        tool_result = next(e for e in events if e["type"] == "tool_result")
        self.assertIn("没有确认通道", tool_result["result"])
        self.assertEqual(events[-1]["type"], "done")

    def test_readonly_tool_skips_confirmation(self):
        """只读工具（calculate）不产生确认事件——不打扰用户。"""
        rounds = [
            [_Chunk(_Delta(tool_calls=[_ToolCall(0, "c1", "calculate",
                                                 '{"expression":"2*3"}')]))],
            [_Chunk(_Delta(content="结果是 6"))],
        ]
        c = ApprovalCoordinator()
        events = _consume_and_approve(rounds, None, c)
        types = [e["type"] for e in events]
        self.assertNotIn(APPROVAL_EVENT, types)
        self.assertIn("tool_start", types)
        self.assertEqual(events[-1]["content"], "结果是 6")


if __name__ == "__main__":
    unittest.main()
