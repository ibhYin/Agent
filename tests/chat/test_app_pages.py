"""P2 应用骨架单测：页面路由、静态托管、错误形状、日志头、启动清扫。"""
import re
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from starlette.testclient import TestClient

import chat.db as chat_db
from agent_engine import architecture
from chat.db import init_db, make_engine
from chat.models import AgentRun
from glassbox.app import create_app

client = TestClient(create_app())


class PageRoutesTest(unittest.TestCase):
    def test_index_page_renders(self):
        resp = client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("智能体 MVP", resp.text)
        # 静态资源 URL 与 Django 时代一致，且模板标签已被真实渲染掉
        self.assertIn("/static/chat/css/app.css", resp.text)
        self.assertNotIn("{% static", resp.text)
        self.assertNotIn("{% load", resp.text)
        # include 进来的主题脚本（渲染后的内容，不再是 include 标签本身）
        self.assertIn("ui_theme", resp.text)

    def test_mcp_page_renders(self):
        resp = client.get("/mcp")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("MCP", resp.text)
        self.assertIn("/static/chat/js/mcp.js", resp.text)

    def test_architecture_page_renders(self):
        resp = client.get("/architecture")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("/static/chat/js/architecture.js", resp.text)

    def test_architecture_data_json(self):
        resp = client.get("/architecture/data")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), architecture.as_dict())

    def test_static_assets_served(self):
        for url, marker in (
            ("/static/chat/js/api.js", "requestJSON"),
            ("/static/chat/css/app.css", "body"),
        ):
            resp = client.get(url)
            self.assertEqual(resp.status_code, url and 200, url)
            self.assertIn(marker, resp.text, url)

    def test_unknown_path_error_shape(self):
        """404 也要 {"error": ...}：前端 api.js 靠 data.error 提取错误文本。"""
        resp = client.get("/definitely-not-a-route")
        self.assertEqual(resp.status_code, 404)
        self.assertIn("error", resp.json())

    def test_wrong_method_error_shape(self):
        resp = client.post("/")
        self.assertEqual(resp.status_code, 405)
        self.assertIn("error", resp.json())

    def test_request_id_header(self):
        resp = client.get("/mcp")
        self.assertRegex(resp.headers.get("X-Request-ID", ""), r"^[0-9a-f]{12}$")


class StartupSweepTest(unittest.TestCase):
    def test_sweep_marks_running_as_interrupted_on_startup(self):
        """lifespan 启动清扫：running → interrupted（对应旧 apps.py::ready()）。"""
        tmp = tempfile.TemporaryDirectory()
        engine = make_engine(Path(tmp.name) / "sweep.sqlite")
        init_db(engine)
        orig = chat_db.SessionLocal
        chat_db.SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
        try:
            with chat_db.session_scope() as s:
                s.add(AgentRun(run_id="stale", kind="chat",
                               session_id="sx", state="running"))
            with TestClient(create_app()) as c:   # with 语法才会触发 lifespan
                resp = c.get("/mcp")
                self.assertEqual(resp.status_code, 200)
            with chat_db.session_scope() as s:
                row = s.scalars(select(AgentRun).where(AgentRun.run_id == "stale")).first()
            self.assertEqual(row.state, "interrupted")
        finally:
            chat_db.SessionLocal = orig
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
