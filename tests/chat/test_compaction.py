"""上下文压缩的测试：摘要生成、落库、复用、失败兜底。

这一层的错误不会报错，只会让模型**悄悄少看一段历史**或者在每一轮
多花一次请求，所以每条都要单独锁住。
"""
import unittest
from unittest.mock import patch

from sqlalchemy import func, select

import agent_engine.memory.compaction as compaction_mod
from agent_engine.memory.compaction import build_summary, rule_digest
from agent_engine.memory.context import MAX_HISTORY_CHARS, _text_length
import chat.db as chat_db
from chat.history import load_for_model, maybe_compact
from chat.models import ChatCompaction, ChatMessage
from tests.chat.test_plan import plain_planner

from tests.chat.base import ClientHarness

CFG = {"base_url": "http://x", "api_key": "k", "model": "m"}


class RuleDigestTest(unittest.TestCase):
    """不调模型的那一路：既是兜底，也是可重复的测试对象。"""

    def test_keeps_the_earliest_instruction(self):
        """「都用中文」这类开场设定，是暴力裁剪里第一个消失的东西。"""
        messages = [
            {"role": "user", "content": "记住：都用中文回答"},
            {"role": "tool", "tool_call_id": "c1", "content": "表" * 5000},
            {"role": "user", "content": "列出 customers 表"},
            {"role": "assistant", "content": "customers 有 5 列"},
        ]
        digest = rule_digest(messages)
        self.assertIn("都用中文", digest)
        self.assertTrue(digest.startswith("<compacted-summary>"))
        self.assertNotIn("表" * 100, digest, "工具正文不该进摘要")

    def test_tool_actions_are_listed(self):
        messages = [
            {"role": "user", "content": "查表"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "query", "arguments": '{"sql": "SELECT 1"}'}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "x" * 800},
        ]
        digest = rule_digest(messages)
        self.assertIn("query", digest)
        self.assertIn("800 字符", digest)

    def test_empty_history(self):
        self.assertEqual(rule_digest([]), "")


class BuildSummaryTest(unittest.TestCase):
    def test_model_output_is_wrapped_in_tags(self):
        with patch.object(compaction_mod, "_ask_model", return_value="## 目标\n查表"):
            text = build_summary([{"role": "user", "content": "查表"}], CFG)
        self.assertTrue(text.startswith("<compacted-summary>"))
        self.assertTrue(text.endswith("</compacted-summary>"))
        self.assertIn("## 目标", text)

    def test_model_echoing_the_tags_does_not_double_wrap(self):
        with patch.object(compaction_mod, "_ask_model",
                          return_value="<compacted-summary>X</compacted-summary>"):
            text = build_summary([{"role": "user", "content": "q"}], CFG)
        self.assertEqual(text.count("<compacted-summary>"), 1)

    def test_model_failure_falls_back_to_rule_digest(self):
        """压缩失败绝不能让这一轮对话失败。"""
        with patch.object(compaction_mod, "_ask_model", side_effect=RuntimeError("boom")):
            text = build_summary([{"role": "user", "content": "都用中文"}], CFG)
        self.assertIn("都用中文", text)
        self.assertTrue(text.startswith("<compacted-summary>"))

    def test_empty_model_output_falls_back(self):
        with patch.object(compaction_mod, "_ask_model", return_value="   "):
            text = build_summary([{"role": "user", "content": "都用中文"}], CFG)
        self.assertIn("都用中文", text)


class MaybeCompactTest(ClientHarness):
    SESSION = "s-compact"

    def _seed(self, turns: int = 30, tool_chars: int = 800) -> None:
        with chat_db.session_scope() as s:
            for n in range(turns):
                s.add(ChatMessage(
                    session_id=self.SESSION, role="user",
                    payload={"role": "user", "content": f"第{n}个问题"}))
                s.add(ChatMessage(
                    session_id=self.SESSION, role="assistant",
                    payload={"role": "assistant", "content": None, "tool_calls": [
                        {"id": f"c{n}", "type": "function",
                         "function": {"name": "query", "arguments": '{"sql": "SELECT 1"}'}}]}))
                s.add(ChatMessage(
                    session_id=self.SESSION, role="tool",
                    payload={"role": "tool", "tool_call_id": f"c{n}",
                             "content": "结" * tool_chars}))

    def _compaction_count(self) -> int:
        with chat_db.session_scope() as s:
            return s.scalar(select(func.count()).select_from(ChatCompaction)) or 0

    def test_short_history_is_left_alone(self):
        self._seed(turns=3, tool_chars=100)
        with patch.object(compaction_mod, "_ask_model") as ask:
            self.assertIsNone(maybe_compact(self.SESSION, CFG))
        ask.assert_not_called()
        self.assertEqual(self._compaction_count(), 0)

    def test_no_compaction_means_plain_payloads(self):
        self._seed(turns=2, tool_chars=100)
        visible = load_for_model(self.SESSION)
        with chat_db.session_scope() as s:
            rows = list(s.scalars(select(ChatMessage).order_by(ChatMessage.id)))
        self.assertEqual(visible, [row.payload for row in rows])

    def test_over_budget_writes_exactly_one_summary(self):
        self._seed()
        with patch.object(compaction_mod, "_ask_model", return_value="摘要正文") as ask:
            row = maybe_compact(self.SESSION, CFG)

        self.assertIsNotNone(row)
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(self._compaction_count(), 1)
        newest = chat_db.SessionLocal().scalars(
            select(ChatMessage).order_by(ChatMessage.id.desc())).first()
        self.assertLess(row.covers_until, newest.id)

    def test_second_call_reuses_the_stored_summary(self):
        """摘要只算一次。每轮重算等于每轮多花一次请求，比不压还贵。"""
        self._seed()
        with patch.object(compaction_mod, "_ask_model", return_value="摘要正文") as ask:
            maybe_compact(self.SESSION, CFG)
            ask.reset_mock()
            self.assertIsNone(maybe_compact(self.SESSION, CFG))
            ask.assert_not_called()
        self.assertEqual(self._compaction_count(), 1)

    def test_previous_summary_is_passed_back_in_to_merge(self):
        self._seed()
        with patch.object(compaction_mod, "_ask_model", return_value="第一版"):
            maybe_compact(self.SESSION, CFG)

        # 再塞一堆新消息逼它压第二次
        with chat_db.session_scope() as s:
            for n in range(30):
                s.add(ChatMessage(
                    session_id=self.SESSION, role="user",
                    payload={"role": "user", "content": f"后续{n}"}))
                s.add(ChatMessage(
                    session_id=self.SESSION, role="tool",
                    payload={"role": "tool", "tool_call_id": f"d{n}",
                             "content": "新" * 800}))

        with patch.object(compaction_mod, "_ask_model", return_value="第二版") as ask:
            maybe_compact(self.SESSION, CFG)

        ask.assert_called_once()
        previous = ask.call_args.kwargs.get("previous_summary")
        if previous is None:                     # 位置参数调用也能过
            previous = ask.call_args.args[2]
        self.assertIn("第一版", previous, "新摘要必须带上旧摘要一起合并")
        self.assertEqual(self._compaction_count(), 2)

    def test_compaction_leaves_headroom_for_following_turns(self):
        """压完要留出上涨空间。

        如果压到刚好等于上限，下一轮一涨就又超，等于每轮都多花一次请求——
        这是这套设计里最贵的错误，所以用"再聊 12 轮只压一次"把它钉住。
        """
        self._seed()
        with patch.object(compaction_mod, "_ask_model", return_value="摘要正文"):
            maybe_compact(self.SESSION, CFG)

        with patch.object(compaction_mod, "_ask_model", return_value="摘要正文") as ask:
            with chat_db.session_scope() as s:
                for n in range(12):
                    s.add(ChatMessage(
                        session_id=self.SESSION, role="user",
                        payload={"role": "user", "content": f"继续{n}"}))
                    s.add(ChatMessage(
                        session_id=self.SESSION, role="tool",
                        payload={"role": "tool", "tool_call_id": f"e{n}",
                                 "content": "续" * 800}))
            for _ in range(12):
                maybe_compact(self.SESSION, CFG)

        self.assertEqual(ask.call_count, 1, "12 轮里应该只再压一次，不是每轮都压")
        self.assertEqual(self._compaction_count(), 2)

    def test_visible_view_stays_within_budget(self):
        self._seed()
        with patch.object(compaction_mod, "_ask_model", return_value="摘要正文"):
            maybe_compact(self.SESSION, CFG)

        visible = load_for_model(self.SESSION)
        self.assertTrue(visible[0]["content"].startswith("<compacted-summary>"))
        self.assertEqual(visible[1]["role"], "user", "摘要之后必须是用户发言，不能是孤立工具返回")
        self.assertLessEqual(sum(_text_length(m) for m in visible), MAX_HISTORY_CHARS)

    def test_model_failure_still_writes_a_rule_summary(self):
        self._seed()
        with patch.object(compaction_mod, "_ask_model", side_effect=RuntimeError("boom")):
            row = maybe_compact(self.SESSION, CFG)
        self.assertIsNotNone(row)
        self.assertIn("第", row.summary)


class ChatStreamCompactionTest(ClientHarness):
    """端到端：压缩要真接在 /chat/stream 上，而不是只在函数里写好了。"""

    SESSION = "s-stream"

    def _seed(self, turns: int = 30, tool_chars: int = 800) -> None:
        with chat_db.session_scope() as s:
            for n in range(turns):
                s.add(ChatMessage(
                    session_id=self.SESSION, role="user",
                    payload={"role": "user", "content": f"第{n}个问题"}))
                s.add(ChatMessage(
                    session_id=self.SESSION, role="tool",
                    payload={"role": "tool", "tool_call_id": f"c{n}",
                             "content": "结" * tool_chars}))

    def _stream(self, message: str = "新问题"):
        captured = {}

        def fake_agent(messages, llm_config=None, mcp_hub=None, cancel=None,
                       approvals=None, **kwargs):
            captured["messages"] = messages
            yield {"type": "done", "content": "ok"}

        with patch("chat.views.stream.run_agent", side_effect=fake_agent), \
                patch("chat.views.stream.run_planned", plain_planner), \
                patch("chat.views.stream.MCPHub") as fake_hub, \
                patch("chat.views.stream.load_specs_safe", return_value=[]):
            fake_hub.return_value = fake_hub
            with self.client.stream(
                    "POST", "/chat/stream",
                    json={"session_id": self.SESSION, "message": message}) as resp:
                body = "".join(resp.iter_text())
        return body, captured.get("messages", [])

    def _compaction_count(self) -> int:
        with chat_db.session_scope() as s:
            return s.scalar(select(func.count()).select_from(ChatCompaction)) or 0

    def test_summary_is_sent_and_announced(self):
        self._seed()
        with patch.object(compaction_mod, "_ask_model", return_value="这之前聊了表结构"):
            body, messages = self._stream()

        self.assertIn('"type": "compaction"', body)
        self.assertTrue(messages[0]["content"].startswith("<compacted-summary>"))
        self.assertIn("这之前聊了表结构", messages[0]["content"])
        self.assertEqual(messages[-1]["content"], "新问题")
        self.assertEqual(self._compaction_count(), 1)

    def test_short_history_sends_no_summary(self):
        self._seed(turns=2, tool_chars=50)
        body, messages = self._stream()
        self.assertNotIn('"type": "compaction"', body)
        self.assertFalse(messages[0]["content"].startswith("<compacted-summary>"))

    def test_model_failure_does_not_break_the_stream(self):
        """压缩失败也必须正常出回答——它只是优化，不是主路径。"""
        self._seed()
        with patch.object(compaction_mod, "_ask_model", side_effect=RuntimeError("boom")):
            body, _ = self._stream()
        self.assertIn('"type": "done"', body)
        self.assertEqual(self._compaction_count(), 1)

    def test_deleting_a_session_drops_its_compactions(self):
        self._seed()
        with patch.object(compaction_mod, "_ask_model", return_value="旧摘要"):
            self._stream()
        with chat_db.session_scope() as s:
            s.add(ChatCompaction(session_id=self.SESSION, covers_until=1, summary="x"))

        self.client.post("/chat/sessions/delete", json={"session_id": self.SESSION})
        self.assertEqual(self._compaction_count(), 0)


if __name__ == "__main__":
    unittest.main()
