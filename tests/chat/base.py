"""chat 层测试公共底座：每个测试一份独立临时 sqlite + TestClient。

Django TestCase 的核心承诺是「每个测试从干净库开始」（事务回滚）。
这里用更直白的等价物：setUp 建新库、tearDown 删掉——sqlite 建库是
毫秒级操作，换来的是测试之间零串扰（引擎的 A2A 线程写库需要真实
提交可见，所以不能用内存库/单连接事务技巧）。
"""
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from starlette.testclient import TestClient

import chat.db as chat_db
from chat.db import init_db, make_engine
from glassbox.app import create_app


class DBHarness(unittest.TestCase):
    """只要数据库的测试（模型、history 投影这类）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.engine = make_engine(Path(self._tmp.name) / "test.sqlite")
        init_db(self.engine)
        self._orig_session_local = chat_db.SessionLocal
        chat_db.SessionLocal = sessionmaker(bind=self.engine, expire_on_commit=False)

    def tearDown(self):
        chat_db.SessionLocal = self._orig_session_local
        self.engine.dispose()   # 释放 sqlite 文件句柄，临时目录才能删干净
        self._tmp.cleanup()

    def one(self, stmt):
        with chat_db.session_scope() as s:
            return s.scalars(stmt).first()

    def seed(self, *rows):
        with chat_db.session_scope() as s:
            for row in rows:
                s.add(row)
                s.flush()   # 按调用顺序落定自增 id 与时间戳（真实写入顺序）


class ClientHarness(DBHarness):
    """要过 HTTP 层的测试：DBHarness 之上加 TestClient（不触发 lifespan，
    与 Django 测试不跑 ready() 清扫的语义一致）。"""

    def setUp(self):
        super().setUp()
        self.client = TestClient(create_app())

    def tearDown(self):
        self.client.close()
        super().tearDown()

    def seed_session(self, session_id, **kwargs):
        from chat.models import ChatSession
        self.seed(ChatSession(session_id=session_id, **kwargs))

    def seed_message(self, session_id, role, payload):
        from chat.models import ChatMessage
        self.seed(ChatMessage(session_id=session_id, role=role, payload=payload))

    def messages_of(self, session_id):
        from chat.models import ChatMessage
        with chat_db.session_scope() as s:
            return list(s.scalars(select(ChatMessage)
                                  .where(ChatMessage.session_id == session_id)
                                  .order_by(ChatMessage.id)))
