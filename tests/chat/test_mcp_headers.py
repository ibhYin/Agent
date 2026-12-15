"""mcp_save / mcp_list 对 headers 的处理（延续 env 的密钥不回显语义）。"""
import unittest

from sqlalchemy import select

from chat.models import MCPServerConfig
from tests.chat.base import ClientHarness


class McpSaveHeadersTest(ClientHarness):
    def test_save_and_list_headers(self):
        resp = self.client.post("/chat/mcp/save", json={
            "name": "remote", "transport": "sse", "url": "http://127.0.0.1:9999/sse",
            "headers": {"Authorization": "Bearer secret"},
        })
        self.assertEqual(resp.status_code, 200)
        row = self.one(select(MCPServerConfig).where(MCPServerConfig.name == "remote"))
        self.assertEqual(row.headers, {"Authorization": "Bearer secret"})

        # 列表只回显键名，不回传值
        listing = self.client.get("/chat/mcp").json()
        remote = next(s for s in listing["servers"] if s["name"] == "remote")
        self.assertEqual(remote["header_keys"], ["Authorization"])
        self.assertNotIn("headers", remote)
        self.assertNotIn("secret", str(listing))

    def test_headers_kept_when_left_blank(self):
        self.client.post("/chat/mcp/save", json={
            "name": "remote", "transport": "sse", "url": "http://127.0.0.1:9999/sse",
            "headers": {"Authorization": "Bearer secret"},
        })
        # 再保存一次不带 headers（模拟编辑时留空）：原值必须保留
        self.client.post("/chat/mcp/save", json={
            "name": "remote", "transport": "sse", "url": "http://127.0.0.1:9999/sse",
        })
        row = self.one(select(MCPServerConfig).where(MCPServerConfig.name == "remote"))
        self.assertEqual(row.headers, {"Authorization": "Bearer secret"})

    def test_headers_rejected_for_stdio(self):
        resp = self.client.post("/chat/mcp/save", json={
            "name": "local", "transport": "stdio", "command": "echo",
            "headers": {"Authorization": "Bearer secret"},
        })
        self.assertEqual(resp.status_code, 400)
        self.assertIn("headers", resp.json()["error"])


class LoadDbSpecsHeadersTest(ClientHarness):
    """数据库行 -> spec 的透传（曾漏掉 headers，导致保存的鉴权不生效）。"""

    def test_load_db_specs_passes_headers(self):
        from chat.models import load_db_specs

        self.seed(MCPServerConfig(
            name="remote", transport="sse", url="http://x/sse",
            headers={"Authorization": "Bearer abc"}))
        specs = [s for s in load_db_specs() if s.name == "remote"]
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].headers, {"Authorization": "Bearer abc"})


if __name__ == "__main__":
    unittest.main()
