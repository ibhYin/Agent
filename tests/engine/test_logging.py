"""agent_engine 日志打点测试：llm_call / llm_retry / tool_call / 审批。

复用 test_react 的假客户端桩（_client/_Delta/_Chunk/_ToolCall/CFG），
不联网、不调真模型。脱敏口径在这里把关：参数、结果、回答正文
一律不出现在任何日志记录里。
"""
import logging
import threading
import unittest
from unittest.mock import patch

import agent_engine.graph.react as agent_mod
from agent_engine.approvals import ApprovalCoordinator
from tests.engine.test_react import (
    CFG,
    _Chunk,
    _Delta,
    _HttpError,
    _ToolCall,
    _Usage,
    _UsageChunk,
    _client,
)


def _round_with_usage(delta_round, prompt=100, completion=20):
    """给一轮分片末尾补 usage 分片（真实服务流末尾就是这么带的）。"""
    return [*delta_round, _UsageChunk(_Usage(prompt, completion, prompt + completion))]


TOOL_THEN_ANSWER = [
    _round_with_usage([_Chunk(_Delta(tool_calls=[
        _ToolCall(0, "call_1", "calculate", '{"expression": "(3+5)*7"}')]))]),
    _round_with_usage([_Chunk(_Delta(content="结果是 56"))]),
]


class AgentLoggingTest(unittest.TestCase):
    def test_llm_and_tool_calls_logged_without_content(self):
        with patch.object(agent_mod, "OpenAI", _client(TOOL_THEN_ANSWER)):
            with self.assertLogs("agent_engine.graph.react", level="INFO") as cm:
                events = list(agent_mod.run_agent(
                    [{"role": "user", "content": "算一下 (3+5)*7"}], CFG))

        self.assertIn("done", [e["type"] for e in events])

        llm = [r for r in cm.records if getattr(r, "event", "") == "llm_call"]
        self.assertEqual(len(llm), 2, "两轮各一条 llm_call")
        first = llm[0]
        self.assertEqual(first.model, "m")
        self.assertEqual(first.iteration, 1)
        self.assertGreaterEqual(first.duration_ms, 0)
        self.assertGreater(first.total_tokens, 0, "usage 数字该进日志（不是敏感信息）")

        tool = [r for r in cm.records if getattr(r, "event", "") == "tool_call"]
        self.assertEqual(len(tool), 1)
        self.assertEqual(tool[0].tool, "calculate")
        self.assertEqual(tool[0].source, "local")
        self.assertEqual(tool[0].status, "ok")
        self.assertGreaterEqual(tool[0].duration_ms, 0)

        joined = " ".join(r.getMessage() for r in cm.records)
        self.assertNotIn("(3+5)*7", joined, "工具参数不该进日志")
        self.assertNotIn("结果是 56", joined, "回答正文不该进日志")
        self.assertNotIn("算一下", joined, "用户消息不该进日志")

    def test_retry_logged_as_warning(self):
        answer = [_Chunk(_Delta(content="好了"))]
        state = {"i": 0}

        class Completions:
            def create(self, **kwargs):
                state["i"] += 1
                if state["i"] == 1:
                    raise _HttpError(429)
                return iter(answer)

        class Client:
            def __init__(self, *a, **k):
                self.chat = type("Chat", (), {"completions": Completions()})()

        with patch.object(agent_mod, "OpenAI", Client), \
                patch.object(agent_mod.time, "sleep"):
            with self.assertLogs("agent_engine.graph.react", level="INFO") as cm:
                events = list(agent_mod.run_agent(
                    [{"role": "user", "content": "hi"}], CFG))

        self.assertEqual(events[-1]["type"], "done")
        retry = [r for r in cm.records if getattr(r, "event", "") == "llm_retry"]
        self.assertTrue(retry)
        self.assertEqual(retry[0].levelname, "WARNING")
        self.assertEqual(retry[0].attempt, 1)
        self.assertGreater(retry[0].delay_s, 0)

    def test_approval_wait_and_decision_logged(self):
        """审批等待 WARNING、决策结果 INFO；工具参数不出现在日志里。"""
        rounds = [
            [_Chunk(_Delta(tool_calls=[_ToolCall(
                0, "call_1", "write_file",
                '{"path": "logging-probe.txt", "content": "probe"}')]))],
            [_Chunk(_Delta(content="写好了"))],
        ]
        coordinator = ApprovalCoordinator()
        events = []
        self.addCleanup(self._cleanup_probe)

        with patch.object(agent_mod, "OpenAI", _client(rounds)):
            with self.assertLogs("agent_engine.graph.react", level="INFO") as cm:
                for ev in agent_mod.run_agent(
                        [{"role": "user", "content": "写个探针文件"}], CFG,
                        approvals=coordinator):
                    events.append(ev)
                    if ev["type"] == "approval_required":
                        # 审批等待会阻塞本线程，决策必须来自另一个线程
                        threading.Thread(
                            target=coordinator.resolve,
                            args=(ev["approval_token"], True),
                            daemon=True).start()

        self.assertEqual(events[-1]["type"], "done")
        wait = [r for r in cm.records if getattr(r, "event", "") == "approval_wait"]
        self.assertTrue(wait)
        self.assertEqual(wait[0].levelname, "WARNING")
        self.assertEqual(wait[0].tool, "write_file")

        done = [r for r in cm.records if getattr(r, "event", "") == "approval_done"]
        self.assertTrue(done)
        self.assertEqual(done[0].levelname, "INFO")
        self.assertEqual(done[0].approved, True)

        joined = " ".join(r.getMessage() for r in cm.records)
        self.assertNotIn("logging-probe", joined, "工具参数不该进日志")

    def test_paused_approval_logged_as_warning(self):
        """A2A 场景：没有同步确认通道时任务暂停，打 WARNING。"""
        rounds = [[_Chunk(_Delta(tool_calls=[
            _ToolCall(0, "call_1", "write_file", '{"path": "p.txt"}')]))]]

        with patch.object(agent_mod, "OpenAI", _client(rounds)):
            with self.assertLogs("agent_engine.graph.react", level="INFO") as cm:
                events = list(agent_mod.run_agent(
                    [{"role": "user", "content": "写文件"}], CFG,
                    pause_on_approval=True))

        self.assertEqual(events[-1]["type"], "paused")
        paused = [r for r in cm.records if getattr(r, "event", "") == "approval_paused"]
        self.assertTrue(paused)
        self.assertEqual(paused[0].levelname, "WARNING")
        self.assertEqual(paused[0].tool, "write_file")

    @staticmethod
    def _cleanup_probe():
        from agent_engine.tools.registry import WORKSPACE

        probe = WORKSPACE / "logging-probe.txt"
        if probe.exists():
            probe.unlink()


if __name__ == "__main__":
    unittest.main()
