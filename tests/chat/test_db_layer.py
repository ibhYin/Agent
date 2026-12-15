"""P1 数据层（SQLAlchemy）单测：表映射、助手方法、与 Django 时代数据的兼容。

兼容性是重点：现有 db.sqlite3 是 Django ORM 写出来的，表名/时间串格式/
JSON 序列化都必须原样可读可写，任何一处不兼容都会在真实库上爆。
"""
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

import chat.db as chat_db
from chat.crypto import decrypt_secret, encrypt_secret
from chat.db import init_db, make_engine, utcnow
from chat.history import load_for_model
from chat.models import (AgentRun, ChatCompaction, ChatMessage, ChatSession,
                         LLMConfig, MCPServerConfig, SkillMode, load_db_specs)
from glassbox.config import SECRET_KEY

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class DBLayerTestBase(unittest.TestCase):
    """公共底座：临时 sqlite + 把 SessionLocal 指过去。"""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.engine = make_engine(Path(cls._tmp.name) / "test.sqlite")
        init_db(cls.engine)
        cls._orig_factory = chat_db.SessionLocal
        chat_db.SessionLocal = sessionmaker(bind=cls.engine, expire_on_commit=False)

    @classmethod
    def tearDownClass(cls):
        chat_db.SessionLocal = cls._orig_factory
        cls._tmp.cleanup()

    def one(self, stmt):
        with chat_db.session_scope() as s:
            return s.scalars(stmt).first()


class TableMappingTest(DBLayerTestBase):
    def test_roundtrip_all_models(self):
        """每张表一插一读：列默认值、JSON 列、时间列都落库正确。"""
        with chat_db.session_scope() as s:
            s.add(ChatMessage(session_id="s1", role="user",
                              payload={"role": "user", "content": "你好"}))
            s.add(ChatSession(session_id="s1", title="测试会话"))
            s.add(LLMConfig(base_url="https://api.example.com",
                            api_key_encrypted="cipher", model="m1"))
            s.add(MCPServerConfig(name="remote", transport="sse",
                                  url="http://x/sse", headers={"A": "b"}))
            s.add(SkillMode(slug="sq", mode="off"))
            s.add(AgentRun(run_id="r1", kind="chat", session_id="s1",
                           checkpoint={"v": 2, "iteration": 3}))
            s.add(ChatCompaction(session_id="s1", covers_until=1, summary="摘要"))

        row = self.one(select(ChatMessage).where(ChatMessage.session_id == "s1"))
        self.assertEqual(row.payload["content"], "你好")
        self.assertEqual(row.role, "user")

        session_row = self.one(select(ChatSession).where(ChatSession.session_id == "s1"))
        self.assertEqual(session_row.orchestration, "auto")   # 默认值
        self.assertIsNotNone(session_row.created_at)
        self.assertIsNotNone(session_row.updated_at)

        llm = self.one(select(LLMConfig))
        self.assertEqual(llm.api_key_encrypted, "cipher")
        self.assertEqual(llm.model, "m1")

        mcp = self.one(select(MCPServerConfig).where(MCPServerConfig.name == "remote"))
        self.assertEqual(mcp.headers, {"A": "b"})
        self.assertTrue(mcp.enabled)                          # 默认值

        run = self.one(select(AgentRun).where(AgentRun.run_id == "r1"))
        self.assertEqual(run.state, "running")                # 默认值
        self.assertEqual(run.checkpoint["iteration"], 3)

        comp = self.one(select(ChatCompaction))
        self.assertEqual(comp.summary, "摘要")

    def test_datetime_format_matches_django(self):
        """sqlite 里落的时间串必须与 Django 的格式逐字符一致
        （YYYY-MM-DD HH:MM:SS.ffffff，6 位微秒），否则新旧数据没法比。"""
        with chat_db.session_scope() as s:
            s.add(ChatMessage(session_id="fmt", role="user", payload={}))
        with self.engine.connect() as conn:
            raw = conn.execute(
                text("SELECT created_at FROM chat_chatmessage WHERE session_id='fmt'")
            ).scalar()
        self.assertRegex(raw or "", r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{6}$")

    def test_reads_django_era_rows(self):
        """手工按 Django 的时间串格式插一行「旧数据」，ORM 能原样读回。"""
        with self.engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO chat_chatmessage (session_id, role, payload, created_at) "
                "VALUES ('old', 'user', '{}', '2026-12-13 08:16:00.123456')"))
        row = self.one(select(ChatMessage).where(ChatMessage.session_id == "old"))
        self.assertIsNotNone(row)
        self.assertEqual(row.created_at.year, 2026)
        self.assertEqual(row.created_at.microsecond, 123456)


class HelperMethodTest(DBLayerTestBase):
    def test_llmconfig_singleton_creates_once(self):
        first = LLMConfig.singleton()
        second = LLMConfig.singleton()
        self.assertEqual(first.id, second.id)

    def test_skill_mode_default_and_set(self):
        self.assertEqual(SkillMode.mode_for("从未设置过"), "both")
        SkillMode.set_mode("sq", "off")
        self.assertEqual(SkillMode.mode_for("sq"), "off")
        SkillMode.set_mode("sq", "explicit")   # update 语义，不是再插一行
        self.assertEqual(SkillMode.mode_for("sq"), "explicit")
        rows = chat_db.SessionLocal().scalars(
            select(SkillMode).where(SkillMode.slug == "sq")).all()
        self.assertEqual(len(rows), 1)

    def test_session_message_count_and_first_user_text(self):
        with chat_db.session_scope() as s:
            s.add(ChatSession(session_id="cnt", title=""))
            s.add(ChatMessage(session_id="cnt", role="user",
                              payload={"role": "user", "content": "第一条"}))
            s.add(ChatMessage(session_id="cnt", role="user",
                              payload={"role": "user", "content": "第二条"}))
            s.add(ChatMessage(session_id="cnt", role="assistant",
                              payload={"role": "assistant", "content": "回答"}))
        row = self.one(select(ChatSession).where(ChatSession.session_id == "cnt"))
        self.assertEqual(row.message_count(), 3)
        self.assertEqual(row.first_user_text(), "第一条")


class ResumableForTest(DBLayerTestBase):
    def test_returns_latest_resumable_run(self):
        with chat_db.session_scope() as s:
            s.add(AgentRun(run_id="done", kind="chat", session_id="rs", state="completed"))
            s.add(AgentRun(run_id="stop", kind="chat", session_id="rs", state="interrupted"))
        run = AgentRun.resumable_for("rs")
        self.assertIsNotNone(run)
        self.assertEqual(run.run_id, "stop")

    def test_expired_when_newer_message_exists(self):
        """会话里出现比断点更新的消息 → 断点过期，不再可恢复。"""
        with chat_db.session_scope() as s:
            run = AgentRun(run_id="old", kind="chat", session_id="ex", state="interrupted")
            s.add(run)
            s.flush()
        # 比这条运行晚 1 秒的用户消息（显式时间戳，避免依赖执行快慢）
        with chat_db.session_scope() as s:
            s.add(ChatMessage(session_id="ex", role="user", payload={},
                              created_at=run.updated_at + timedelta(seconds=1)))
        self.assertIsNone(AgentRun.resumable_for("ex"))

    def test_mixed_django_and_new_timestamps(self):
        """时区口径金丝雀：Django 时代的旧数据 + 新写入共存时，比较必须
        按同一 UTC 口径。若新代码误写本地时间（UTC+8），旧 UTC 消息会显得
        「比新运行还旧」，过期断点会被误判为可恢复。"""
        # Django 时代的运行记录（裸 SQL，格式与真实旧库一致）
        with self.engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO chat_agentrun (run_id, kind, session_id, state, error, "
                "iteration, usage, artifacts, checkpoint, history, created_at, updated_at) "
                "VALUES ('mix', 'chat', 'mix', 'interrupted', '', 0, '{}', '[]', '{}', '[]', "
                "'2026-12-15 20:00:00.000000', '2026-12-15 20:00:00.000000')"))
        # 先验证裸插入本身成立
        self.assertIsNotNone(AgentRun.resumable_for("mix"))
        # 旧消息：比运行晚半小时（UTC 口径下）→ 断点应判过期
        with self.engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO chat_chatmessage (session_id, role, payload, created_at) "
                "VALUES ('mix', 'user', '{}', '2026-12-15 20:30:00.000000')"))
        self.assertIsNone(AgentRun.resumable_for("mix"))
        # 新写入的消息（utcnow，必然晚于旧消息）同样让断点过期
        with chat_db.session_scope() as s:
            s.add(ChatMessage(session_id="mix", role="user", payload={}))
        self.assertIsNone(AgentRun.resumable_for("mix"))


class HistoryProjectionTest(DBLayerTestBase):
    def test_load_for_model_without_compaction(self):
        with chat_db.session_scope() as s:
            s.add(ChatMessage(session_id="h1", role="user",
                              payload={"role": "user", "content": "问题"}))
            s.add(ChatMessage(session_id="h1", role="assistant",
                              payload={"role": "assistant", "content": "回答"}))
        self.assertEqual(load_for_model("h1"),
                         [{"role": "user", "content": "问题"},
                          {"role": "assistant", "content": "回答"}])

    def test_load_for_model_with_compaction(self):
        with chat_db.session_scope() as s:
            s.add(ChatMessage(session_id="h2", role="user",
                              payload={"role": "user", "content": "被压掉的"}))
            s.add(ChatCompaction(session_id="h2", covers_until=1, summary="此前讨论了X"))
            s.add(ChatMessage(session_id="h2", role="user",
                              payload={"role": "user", "content": "最新的"}))
        self.assertEqual(load_for_model("h2"),
                         [{"role": "user", "content": "此前讨论了X"},
                          {"role": "user", "content": "最新的"}])


class LoadDbSpecsTest(DBLayerTestBase):
    def test_enabled_only_and_headers_passthrough(self):
        with chat_db.session_scope() as s:
            s.add(MCPServerConfig(name="remote", transport="sse",
                                  url="http://x/sse",
                                  headers={"Authorization": "Bearer abc"}))
            s.add(MCPServerConfig(name="off", transport="sse",
                                  url="http://y/sse", enabled=False))
            s.add(MCPServerConfig(name="broken", transport="stdio"))  # 缺 command，无效
        specs = {s.name: s for s in load_db_specs()}
        self.assertNotIn("off", specs)
        self.assertNotIn("broken", specs)
        self.assertEqual(specs["remote"].headers, {"Authorization": "Bearer abc"})


class CryptoCompatTest(unittest.TestCase):
    def test_roundtrip(self):
        cipher = encrypt_secret("sk-test-123")
        self.assertNotIn("sk-test-123", cipher)
        self.assertEqual(decrypt_secret(cipher), "sk-test-123")

    def test_invalid_token_returns_empty(self):
        self.assertEqual(decrypt_secret("not-a-fernet-payload"), "")

    def test_key_derivation_matches_django_era(self):
        """派生逻辑必须与 Django 时代逐字一致，否则库里已加密的 Key 解不开。"""
        import base64
        import hashlib
        import hmac

        from cryptography.fernet import Fernet

        digest = hmac.new(SECRET_KEY.encode(), b"agent-ybh-llm-key",
                          hashlib.sha256).digest()
        legacy_fernet = Fernet(base64.urlsafe_b64encode(digest))
        cipher = legacy_fernet.encrypt("旧库里的密文".encode()).decode()
        self.assertEqual(decrypt_secret(cipher), "旧库里的密文")
        self.assertEqual(legacy_fernet.decrypt(encrypt_secret("新密文").encode()).decode(),
                         "新密文")


class EngineDecoupledFromChatTest(unittest.TestCase):
    def test_mcp_config_imports_without_chat(self):
        """引擎解耦的回归钉子：agent_engine.mcp.config 不得再 import chat。"""
        code = (
            "import sys; import agent_engine.mcp.config; "
            "assert 'chat' not in sys.modules, '引擎又 import 了 chat 层'; "
            "print('ok')"
        )
        proc = subprocess.run([sys.executable, "-c", code], cwd=PROJECT_ROOT,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


if __name__ == "__main__":
    unittest.main()
