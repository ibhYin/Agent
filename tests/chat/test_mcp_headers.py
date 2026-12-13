"""mcp_save / mcp_list 对 headers 的处理（延续 env 的密钥不回显语义）。"""
import json

from django.test import TestCase

from chat.models import MCPServerConfig


class McpSaveHeadersTest(TestCase):
    def test_save_and_list_headers(self):
        from django.test import Client
        resp = Client().post("/chat/mcp/save", content_type="application/json", data=json.dumps({
            "name": "remote", "transport": "sse", "url": "http://127.0.0.1:9999/sse",
            "headers": {"Authorization": "Bearer secret"},
        }))
        self.assertEqual(resp.status_code, 200)
        row = MCPServerConfig.objects.get(name="remote")
        self.assertEqual(row.headers, {"Authorization": "Bearer secret"})

        # 列表只回显键名，不回传值
        listing = Client().get("/chat/mcp").json()
        remote = next(s for s in listing["servers"] if s["name"] == "remote")
        self.assertEqual(remote["header_keys"], ["Authorization"])
        self.assertNotIn("headers", remote)
        self.assertNotIn("secret", json.dumps(listing))

    def test_headers_kept_when_left_blank(self):
        from django.test import Client
        client = Client()
        client.post("/chat/mcp/save", content_type="application/json", data=json.dumps({
            "name": "remote", "transport": "sse", "url": "http://127.0.0.1:9999/sse",
            "headers": {"Authorization": "Bearer secret"},
        }))
        # 再保存一次不带 headers（模拟编辑时留空）：原值必须保留
        client.post("/chat/mcp/save", content_type="application/json", data=json.dumps({
            "name": "remote", "transport": "sse", "url": "http://127.0.0.1:9999/sse",
        }))
        self.assertEqual(MCPServerConfig.objects.get(name="remote").headers,
                         {"Authorization": "Bearer secret"})

    def test_headers_rejected_for_stdio(self):
        from django.test import Client
        resp = Client().post("/chat/mcp/save", content_type="application/json", data=json.dumps({
            "name": "local", "transport": "stdio", "command": "echo",
            "headers": {"Authorization": "Bearer secret"},
        }))
        self.assertEqual(resp.status_code, 400)
        self.assertIn("headers", resp.json()["error"])


class LoadDbSpecsHeadersTest(TestCase):
    """数据库行 -> spec 的透传（曾漏掉 headers，导致保存的鉴权不生效）。"""

    def test_load_db_specs_passes_headers(self):
        from agent_engine.mcp.config import load_db_specs

        MCPServerConfig.objects.create(
            name="remote", transport="sse", url="http://x/sse",
            headers={"Authorization": "Bearer abc"})
        specs = [s for s in load_db_specs() if s.name == "remote"]
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].headers, {"Authorization": "Bearer abc"})
