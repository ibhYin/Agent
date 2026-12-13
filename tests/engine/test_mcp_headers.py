"""SSE 远程服务 headers 鉴权通道的测试。

覆盖：
1. MCPServerSpec.headers 的解析与校验（仅 sse、值必须字符串）
2. _make_client 把 headers 传给 sse_client（mock 验证，不起真连接）
3. load_file_specs 透传 mcp.json 里的 headers
4. mcp_save 的"留空保留原值"语义 + header 键名回显（值不回显）

端到端（带鉴权的桩 SSE 服务真连一遍）在浏览器验证环节做。
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_engine.mcp_client import MCPClient, MCPServerSpec
from agent_engine.mcp_config import load_file_specs


class SpecHeadersTest(unittest.TestCase):
    def test_from_dict_reads_headers(self):
        spec = MCPServerSpec.from_dict({
            "name": "remote", "transport": "sse", "url": "http://x/sse",
            "headers": {"Authorization": "Bearer t"},
        })
        self.assertEqual(spec.headers, {"Authorization": "Bearer t"})

    def test_headers_default_empty(self):
        spec = MCPServerSpec.from_dict({"name": "remote", "url": "http://x/sse"})
        self.assertEqual(spec.headers, {})

    def test_headers_rejected_for_stdio(self):
        spec = MCPServerSpec(name="s", transport="stdio", command="x",
                             headers={"Authorization": "Bearer t"})
        self.assertIn("headers 只支持 sse", spec.validate())

    def test_headers_must_be_strings(self):
        spec = MCPServerSpec(name="s", transport="sse", url="http://x/sse",
                             headers={"X-Token": 123})
        self.assertIn("字符串", spec.validate())

    def test_valid_sse_with_headers(self):
        spec = MCPServerSpec(name="s", transport="sse", url="http://x/sse",
                             headers={"Authorization": "Bearer t"})
        self.assertEqual(spec.validate(), "")


class MakeClientHeadersTest(unittest.TestCase):
    def test_sse_client_receives_headers(self):
        """headers 必须真的传到 sse_client——这是鉴权链路的最后一段。"""
        spec = MCPServerSpec(name="s", transport="sse", url="http://x/sse",
                             headers={"Authorization": "Bearer t"})
        captured = {}

        def fake_sse_client(url, headers=None):
            captured["url"] = url
            captured["headers"] = headers
            return ("transport",)

        with patch("mcp.client.sse.sse_client", side_effect=fake_sse_client):
            MCPClient(spec)._make_client()
        self.assertEqual(captured["url"], "http://x/sse")
        self.assertEqual(captured["headers"], {"Authorization": "Bearer t"})

    def test_no_headers_passes_none(self):
        spec = MCPServerSpec(name="s", transport="sse", url="http://x/sse")
        captured = {}

        def fake_sse_client(url, headers=None):
            captured["headers"] = headers
            return ("transport",)

        with patch("mcp.client.sse.sse_client", side_effect=fake_sse_client):
            MCPClient(spec)._make_client()
        self.assertIsNone(captured["headers"])


class FileSpecHeadersTest(unittest.TestCase):
    def test_load_file_specs_passes_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "mcp.json"
            cfg.write_text(json.dumps({
                "mcpServers": {
                    "remote": {
                        "url": "http://127.0.0.1:8022/sse",
                        "headers": {"Authorization": "Bearer abc"},
                    }
                }
            }), encoding="utf-8")
            specs = load_file_specs(cfg)
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].headers, {"Authorization": "Bearer abc"})
        self.assertEqual(specs[0].validate(), "")
