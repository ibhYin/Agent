"""P3 JSON 接口单测：会话/历史/配置/技能/工具/恢复锚点/MCP 管理。"""
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from starlette.testclient import TestClient

import chat.db as chat_db
from chat.db import init_db, make_engine
from chat.models import (AgentRun, ChatCompaction, ChatMessage, ChatSession,
                         LLMConfig, MCPServerConfig)
from glassbox.app import create_app

client = TestClient(create_app())


class APIBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.engine = make_engine(Path(cls._tmp.name) / "api.sqlite")
        init_db(cls.engine)
        cls._orig = chat_db.SessionLocal
        chat_db.SessionLocal = sessionmaker(bind=cls.engine, expire_on_commit=False)

    @classmethod
    def tearDownClass(cls):
        chat_db.SessionLocal = cls._orig
        cls._tmp.cleanup()

    def one(self, stmt):
        with chat_db.session_scope() as s:
            return s.scalars(stmt).first()


class SessionsLifecycleTest(APIBase):
    def test_create_list_rename_delete(self):
        resp = client.post("/chat/sessions/create", json={"title": "求职"})
        self.assertEqual(resp.status_code, 200)
        sid = resp.json()["session"]["session_id"]
        self.assertEqual(resp.json()["session"]["title"], "求职")

        listing = client.get("/chat/sessions").json()["sessions"]
        row = next(s for s in listing if s["session_id"] == sid)
        self.assertEqual(row["title"], "求职")
        self.assertEqual(row["message_count"], 0)

        # 改名
        resp = client.post("/chat/sessions/rename",
                           json={"session_id": sid, "title": "面试准备"})
        self.assertEqual(resp.json()["ok"], True)
        self.assertEqual(self.one(select(ChatSession)
                                  .where(ChatSession.session_id == sid)).title, "面试准备")
        # 不存在的会话 404；缺 session_id 400
        self.assertEqual(client.post("/chat/sessions/rename",
                                     json={"session_id": "ghost", "title": "x"}).status_code, 404)
        self.assertEqual(client.post("/chat/sessions/rename", json={"title": "x"}).status_code, 400)

        # 删除：三张表都清
        with chat_db.session_scope() as s:
            s.add(ChatMessage(session_id=sid, role="user", payload={"role": "user"}))
            s.add(ChatCompaction(session_id=sid, covers_until=1, summary="s"))
        resp = client.post("/chat/sessions/delete", json={"session_id": sid})
        self.assertEqual(resp.json()["ok"], True)
        self.assertIsNone(self.one(select(ChatSession)
                                   .where(ChatSession.session_id == sid)))
        self.assertIsNone(self.one(select(ChatMessage)
                                   .where(ChatMessage.session_id == sid)))
        self.assertIsNone(self.one(select(ChatCompaction)
                                   .where(ChatCompaction.session_id == sid)))

    def test_empty_body_create(self):
        """空 body = {} 的语义（原 _json_body 行为）：新建会话可不带参数。"""
        resp = client.post("/chat/sessions/create")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["session"]["title"], "新对话")

    def test_invalid_json_body_400(self):
        resp = client.post("/chat/sessions/create",
                           content=b"{not json",
                           headers={"Content-Type": "application/json"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("error", resp.json())


class HistoryPlansTest(APIBase):
    def test_history_attaches_plan_to_right_turn(self):
        sid = "hist-1"
        with chat_db.session_scope() as s:
            m1 = ChatMessage(session_id=sid, role="user",
                             payload={"role": "user", "content": "第一轮"})
            s.add(m1)
            s.flush()
            run = AgentRun(run_id="hp1", kind="chat", session_id=sid,
                           checkpoint={"v": 2, "plan": {"steps": [{"id": 1}], "phase": "execute"}})
            s.add(run)
            s.flush()
            m2 = ChatMessage(session_id=sid, role="user",
                             payload={"role": "user", "content": "第二轮"})
            s.add(m2)

        data = client.get("/chat/history", params={"session_id": sid}).json()
        self.assertEqual(data["orchestration"], "auto")
        messages = data["messages"]
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0]["content"], "第一轮")
        self.assertEqual(messages[0]["plan"]["phase"], "execute")   # 计划挂在它之前的轮
        self.assertNotIn("plan", messages[1])

        # 只加在接口返回里，不写回数据库（私有字段会原样发给模型）
        db_row = self.one(select(ChatMessage)
                          .where(ChatMessage.session_id == sid,
                                 ChatMessage.role == "user"))
        self.assertNotIn("plan", db_row.payload)


class ConfigTest(APIBase):
    def test_config_save_and_read(self):
        # .env 是否配置过因机器而异（真实目录里有 .env、干净克隆没有）：
        # 「两层来源」的断言在固定环境下做——桩掉 env 侧，视为未配置
        from unittest.mock import patch
        with patch("chat.views.config.config.get_config",
                   return_value={"base_url": "", "api_key": "", "model": ""}):
            fresh = client.get("/chat/config").json()
            self.assertEqual(fresh["source"], ".env")
            self.assertFalse(fresh["api_key_configured"])

        resp = client.post("/chat/config-save", json={
            "base_url": "http://127.0.0.1:18099", "model": "stub-model",
            "api_key": "sk-plain-secret-value"})
        self.assertEqual(resp.json()["ok"], True)

        now = client.get("/chat/config").json()
        self.assertEqual(now["source"], "数据库")
        self.assertEqual(now["base_url"], "http://127.0.0.1:18099")
        self.assertTrue(now["api_key_configured"])
        self.assertNotIn("sk-plain-secret-value", str(now))   # 明文永不回传

        # 库里存的是密文，不是明文
        row = self.one(select(LLMConfig))
        self.assertNotEqual(row.api_key_encrypted, "sk-plain-secret-value")
        self.assertTrue(row.api_key_encrypted.startswith("gAAAA"))

        # 再保存不带 api_key：已存的 key 保持原样
        client.post("/chat/config-save", json={"model": "stub-model-2"})
        row = self.one(select(LLMConfig))
        self.assertEqual(row.model, "stub-model-2")
        self.assertNotEqual(row.api_key_encrypted, "")


class SkillsTest(APIBase):
    def test_list_and_set_mode(self):
        items = client.get("/chat/skills").json()["skills"]
        self.assertGreaterEqual(len(items), 1)
        self.assertTrue(all(i["mode"] == "both" for i in items))

        slug = items[0]["slug"]
        resp = client.post("/chat/skills-mode", json={"slug": slug, "mode": "off"})
        self.assertEqual(resp.json()["ok"], True)
        items = client.get("/chat/skills").json()["skills"]
        self.assertEqual(next(i for i in items if i["slug"] == slug)["mode"], "off")

    def test_mode_validation(self):
        self.assertEqual(client.post("/chat/skills-mode",
                                     json={"slug": "x", "mode": "nope"}).status_code, 400)
        self.assertEqual(client.post("/chat/skills-mode",
                                     json={"slug": "", "mode": "off"}).status_code, 400)
        resp = client.post("/chat/skills-mode", json={"slug": "不存在的技能", "mode": "off"})
        self.assertEqual(resp.status_code, 404)


class ToolsTest(APIBase):
    def test_local_tools_listed(self):
        data = client.get("/chat/tools").json()
        self.assertGreaterEqual(data["local_count"], 1)
        self.assertEqual(data["mcp_count"], 0)
        names = {t["function"]["name"] for t in data["tools"]}
        self.assertIn("load_skill", names)   # 冷启动也要有（_ensure_skills 的意义）


class PendingRunTest(APIBase):
    def test_pending_flow(self):
        self.assertEqual(client.get("/chat/runs/pending",
                                    params={"session_id": "none"}).json(), {"run": None})
        self.assertEqual(client.get("/chat/runs/pending").status_code, 400)

        with chat_db.session_scope() as s:
            s.add(AgentRun(run_id="p1", kind="chat", session_id="pend",
                           state="interrupted"))
        run = client.get("/chat/runs/pending", params={"session_id": "pend"}).json()["run"]
        self.assertEqual(run["run_id"], "p1")
        self.assertEqual(run["state"], "interrupted")
        self.assertFalse(run["awaiting_plan"])

        # 计划确认挂起 → awaiting_plan 标志
        with chat_db.session_scope() as s:
            row = s.scalars(select(AgentRun).where(AgentRun.run_id == "p1")).first()
            row.checkpoint = {"v": 2, "plan": {"phase": "confirm", "steps": []}}
        run = client.get("/chat/runs/pending", params={"session_id": "pend"}).json()["run"]
        self.assertTrue(run["awaiting_plan"])

    def test_pending_is_kind_agnostic(self):
        """原实现如此：pending 不过滤 kind（A2A 任务也会出现在会话的锚点里），
        kind 校验发生在恢复端点 resume_run（P4 迁入时钉住）。"""
        with chat_db.session_scope() as s:
            s.add(AgentRun(run_id="task-1", kind="a2a", session_id="a2a-x",
                           state="interrupted"))
        run = client.get("/chat/runs/pending",
                         params={"session_id": "a2a-x"}).json()["run"]
        self.assertEqual(run["run_id"], "task-1")


class OrchestrationTest(APIBase):
    def test_set_mode(self):
        resp = client.post("/chat/sessions/create", json={})
        sid = resp.json()["session"]["session_id"]
        self.assertEqual(client.post("/chat/orchestration",
                                     json={"session_id": sid, "mode": "plan"}).json()["ok"], True)
        data = client.get("/chat/history", params={"session_id": sid}).json()
        self.assertEqual(data["orchestration"], "plan")
        self.assertEqual(client.post("/chat/orchestration",
                                     json={"session_id": "ghost", "mode": "off"}).status_code, 404)
        self.assertEqual(client.post("/chat/orchestration",
                                     json={"session_id": sid, "mode": "bad"}).status_code, 400)


class McpEndpointsTest(APIBase):
    def test_save_list_delete_toggle(self):
        resp = client.post("/chat/mcp/save", json={
            "name": "remote", "transport": "sse", "url": "http://127.0.0.1:9999/sse",
            "headers": {"Authorization": "Bearer secret"}})
        self.assertEqual(resp.json()["created"], True)

        listing = client.get("/chat/mcp").json()["servers"]
        remote = next(s for s in listing if s["name"] == "remote")
        self.assertEqual(remote["header_keys"], ["Authorization"])
        self.assertNotIn("headers", remote)              # 值不回显
        self.assertNotIn("secret", resp.text + str(listing))

        # 保存时不带 headers → 保留原值
        client.post("/chat/mcp/save", json={
            "name": "remote", "transport": "sse", "url": "http://127.0.0.1:9999/sse"})
        row = self.one(select(MCPServerConfig).where(MCPServerConfig.name == "remote"))
        self.assertEqual(row.headers, {"Authorization": "Bearer secret"})

        # 启停
        self.assertEqual(client.post("/chat/mcp/toggle",
                                     json={"name": "remote", "enabled": False}).json()["enabled"], False)
        self.assertEqual(client.post("/chat/mcp/toggle",
                                     json={"name": "ghost"}).status_code, 404)

        # 删除
        self.assertEqual(client.post("/chat/mcp/delete", json={"name": "remote"}).json()["ok"], True)
        self.assertEqual(client.post("/chat/mcp/delete", json={"name": "remote"}).status_code, 404)

    def test_save_validation(self):
        # stdio 缺 command
        resp = client.post("/chat/mcp/save", json={"name": "bad", "transport": "stdio"})
        self.assertEqual(resp.status_code, 400)
        # stdio cwd 不存在被当场拦下
        resp = client.post("/chat/mcp/save", json={
            "name": "badcwd", "transport": "stdio", "command": "echo",
            "cwd": "/definitely/not/exists"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("工作目录不存在", resp.json()["error"])

    def test_test_endpoint_invalid_spec(self):
        resp = client.post("/chat/mcp/test", json={"transport": "stdio"})
        self.assertEqual(resp.status_code, 400)

    def test_builtin_catalog(self):
        builtins = client.get("/chat/mcp/builtin").json()["builtins"]
        names = {b["name"] for b in builtins}
        self.assertIn("sqlite", names)
        self.assertIn("filesystem", names)

    def test_confirm_requires_name_and_digest(self):
        resp = client.post("/chat/mcp/confirm", json={"name": "x"})
        self.assertEqual(resp.status_code, 400)
        resp = client.post("/chat/mcp/confirm", json={"name": "ghost", "digest": "d"})
        self.assertEqual(resp.status_code, 404)


if __name__ == "__main__":
    unittest.main()
