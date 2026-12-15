"""技能调用策略的 Web 层测试。

覆盖：SkillMode 模型默认值、/chat/skills 列表、/chat/skills-mode 保存、
以及 chat_stream 里显式调用（/命令）的 off 短路与落库原文。
run_agent 被替换，不联网。
"""
import json
from unittest.mock import patch

from sqlalchemy import func, select

import chat.db as chat_db
from chat.models import ChatMessage, SkillMode
from tests.chat.base import ClientHarness
from tests.chat.test_plan import plain_planner


class SkillModeModelTest(ClientHarness):
    def test_mode_for_defaults_to_both(self):
        self.assertEqual(SkillMode.mode_for("any-skill"), "both")

    def test_set_mode_and_read_back(self):
        SkillMode.set_mode("fs", "explicit")
        self.assertEqual(SkillMode.mode_for("fs"), "explicit")
        SkillMode.set_mode("fs", "off")  # 同 slug 是更新不是再插一行
        self.assertEqual(SkillMode.mode_for("fs"), "off")
        with chat_db.session_scope() as s:
            count = s.scalar(select(func.count()).select_from(SkillMode)
                             .where(SkillMode.slug == "fs"))
        self.assertEqual(count, 1)


class SkillEndpointsTest(ClientHarness):
    def test_skills_list(self):
        resp = self.client.get("/chat/skills")
        self.assertEqual(resp.status_code, 200)
        skills = resp.json()["skills"]
        self.assertTrue(len(skills) >= 1)
        for item in skills:
            self.assertIn("slug", item)
            self.assertIn("mode", item)
            self.assertEqual(item["mode"], "both")  # 没改过策略，全是默认

    def test_mode_save_valid(self):
        # 用真实存在的技能（列表第一个），避免依赖具体目录名
        slug = self.client.get("/chat/skills").json()["skills"][0]["slug"]
        resp = self.client.post("/chat/skills-mode",
                                json={"slug": slug, "mode": "explicit"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(SkillMode.mode_for(slug), "explicit")

    def test_mode_save_rejects_bad_mode(self):
        resp = self.client.post("/chat/skills-mode",
                                json={"slug": "whatever", "mode": "sometimes"})
        self.assertEqual(resp.status_code, 400)

    def test_mode_save_rejects_unknown_slug(self):
        resp = self.client.post("/chat/skills-mode",
                                json={"slug": "no-such-skill", "mode": "off"})
        self.assertEqual(resp.status_code, 404)


class SlashInvocationStreamTest(ClientHarness):
    """chat_stream 对 /命令 的处理：off 短路、落库原文。"""

    def _create_session_and_send(self, message):
        with self.client.stream("POST", "/chat/stream",
                                json={"session_id": "stest", "message": message}) as resp:
            # 消费一遍生成器，让 worker 线程跑完落库，也拿到完整 SSE 文本供断言用
            self._sse_text = "".join(resp.iter_text())
        return resp

    def _done_content(self, resp):
        for line in self._sse_text.splitlines():
            if line.startswith("data: "):
                event = json.loads(line[6:])
                if event.get("type") == "done":
                    return event.get("content", "")
        return None

    def _first_skill_slug(self):
        return self.client.get("/chat/skills").json()["skills"][0]["slug"]

    def test_off_skill_short_circuits_without_llm(self):
        slug = self._first_skill_slug()
        SkillMode.set_mode(slug, "off")
        with patch("chat.views.stream.run_agent") as mocked, \
                patch("chat.views.stream.run_planned", plain_planner), \
                patch("chat.views.stream.load_specs_safe", return_value=[]):
            resp = self._create_session_and_send(f"/{slug} 查数据")
        mocked.assert_not_called()  # 停用技能不能调 LLM
        self.assertIn("已停用", self._done_content(resp))
        # 落库：用户原文 + assistant 提示
        rows = self.messages_of("stest")
        self.assertEqual([r.role for r in rows], ["user", "assistant"])
        self.assertEqual(rows[0].payload["content"], f"/{slug} 查数据")  # 原文，不是展开版

    def test_explicit_mode_reaches_agent(self):
        slug = self._first_skill_slug()
        SkillMode.set_mode(slug, "explicit")
        captured = {}

        def fake_run_agent(messages, *args, **kwargs):
            captured["last_user"] = messages[-1]
            yield {"type": "done", "content": "ok"}

        with patch("chat.views.stream.run_agent", side_effect=fake_run_agent), \
                patch("chat.views.stream.run_planned", plain_planner), \
                patch("chat.views.stream.load_specs_safe", return_value=[]):
            self._create_session_and_send(f"/{slug} 查数据")
        # 发给模型的是展开版（含技能正文），落库的是原文
        self.assertIn("显式调用", captured["last_user"]["content"])
        stored = next(r for r in self.messages_of("stest") if r.role == "user")
        self.assertEqual(stored.payload["content"], f"/{slug} 查数据")

    def test_unknown_command_goes_to_llm_verbatim(self):
        captured = {}

        def fake_run_agent(messages, *args, **kwargs):
            captured["last_user"] = messages[-1]
            yield {"type": "done", "content": "ok"}

        with patch("chat.views.stream.run_agent", side_effect=fake_run_agent), \
                patch("chat.views.stream.run_planned", plain_planner), \
                patch("chat.views.stream.load_specs_safe", return_value=[]):
            self._create_session_and_send("/usr/bin/python 是什么")
        self.assertEqual(captured["last_user"]["content"], "/usr/bin/python 是什么")


if __name__ == "__main__":
    unittest.main()
