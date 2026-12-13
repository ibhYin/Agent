"""会话与聊天流的 Django 层测试。

重点验证多会话改造没有破坏"消息按 session 隔离"这条老约定，
以及新加的空会话、重命名、删除、自动标题这些行为。
不联网：run_agent 与 MCPHub 都被替换，只测持久化与 HTTP 层。
"""
from tests.chat.test_plan import plain_planner
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from agent_engine import architecture
from agent_engine.paths import PROJECT_ROOT
from chat import disconnect, views
from chat.views import stream
from chat.models import ChatMessage, ChatSession, MCPServerConfig


class SessionEndpointTest(TestCase):
    def test_list_is_empty_initially(self):
        resp = self.client.get("/chat/sessions")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["sessions"], [])

    def test_create_empty_session(self):
        resp = self.client.post(
            "/chat/sessions/create",
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["session"]["title"], "新对话")
        self.assertEqual(data["session"]["message_count"], 0)
        self.assertEqual(ChatSession.objects.count(), 1)

    def test_create_with_title(self):
        resp = self.client.post(
            "/chat/sessions/create",
            data=json.dumps({"title": "我的会话"}),
            content_type="application/json",
        )
        self.assertEqual(resp.json()["session"]["title"], "我的会话")

    def test_rename(self):
        ChatSession.objects.create(session_id="s1", title="旧标题")
        resp = self.client.post(
            "/chat/sessions/rename",
            data=json.dumps({"session_id": "s1", "title": "新标题"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(ChatSession.objects.get(session_id="s1").title, "新标题")

    def test_rename_missing_session_is_404(self):
        resp = self.client.post(
            "/chat/sessions/rename",
            data=json.dumps({"session_id": "nope", "title": "x"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 404)

    def test_delete_removes_session_and_messages(self):
        ChatSession.objects.create(session_id="s1", title="t")
        ChatMessage.objects.create(session_id="s1", role="user", payload={"role": "user", "content": "hi"})
        ChatMessage.objects.create(session_id="s2", role="user", payload={"role": "user", "content": "other"})

        resp = self.client.post(
            "/chat/sessions/delete",
            data=json.dumps({"session_id": "s1"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(ChatSession.objects.filter(session_id="s1").exists())
        self.assertFalse(ChatMessage.objects.filter(session_id="s1").exists())
        # 别的会话不受影响——这是最容易写错的地方
        self.assertTrue(ChatMessage.objects.filter(session_id="s2").exists())

    def test_empty_title_falls_back_to_first_user_text(self):
        ChatSession.objects.create(session_id="s1", title="")
        ChatMessage.objects.create(
            session_id="s1", role="user", payload={"role": "user", "content": "第一句话"}
        )
        resp = self.client.get("/chat/sessions")
        row = resp.json()["sessions"][0]
        self.assertEqual(row["title"], "第一句话")


class ChatStreamSessionTest(TestCase):
    """chat_stream 首次收到消息时应自动建会话，并用这条消息做标题。"""

    def _post_stream(self, payload):
        with patch("chat.views.stream.run_agent") as fake_agent, \
                patch("chat.views.stream.run_planned", plain_planner), patch("chat.views.stream.MCPHub") as fake_hub:
            fake_agent.return_value = iter([{"type": "done", "content": "ok"}])
            fake_hub.return_value = fake_hub
            resp = self.client.post(
                "/chat/stream",
                data=json.dumps(payload),
                content_type="application/json",
            )
            # 消费流，确保生成器跑完
            b"".join(resp.streaming_content)
        return resp

    def test_creates_session_with_title_from_first_message(self):
        self._post_stream({"session_id": "abc", "message": "帮我算一下"})
        session = ChatSession.objects.get(session_id="abc")
        self.assertEqual(session.title, "帮我算一下")
        self.assertEqual(ChatMessage.objects.filter(session_id="abc", role="user").count(), 1)

    def test_keeps_auto_title_on_second_message(self):
        self._post_stream({"session_id": "abc", "message": "第一句"})
        self._post_stream({"session_id": "abc", "message": "第二句"})
        self.assertEqual(ChatSession.objects.get(session_id="abc").title, "第一句")

    def test_generates_id_when_missing(self):
        self._post_stream({"message": "没有 session_id"})
        self.assertEqual(ChatSession.objects.count(), 1)
        self.assertNotEqual(ChatSession.objects.first().session_id, "")

    def test_final_answer_is_persisted(self):
        """最终回答只出现在 done 事件里，必须落库，否则刷新后答案消失。"""
        self._post_stream({"session_id": "abc", "message": "嗨"})
        rows = list(ChatMessage.objects.filter(session_id="abc").order_by("created_at"))
        self.assertEqual([r.role for r in rows], ["user", "assistant"])
        self.assertEqual(rows[-1].payload["content"], "ok")

    def test_messages_are_isolated_between_sessions(self):
        self._post_stream({"session_id": "a", "message": "会话 A"})
        self._post_stream({"session_id": "b", "message": "会话 B"})

        resp_a = self.client.get("/chat/history", {"session_id": "a"})
        resp_b = self.client.get("/chat/history", {"session_id": "b"})
        users_a = [m["content"] for m in resp_a.json()["messages"] if m["role"] == "user"]
        users_b = [m["content"] for m in resp_b.json()["messages"] if m["role"] == "user"]
        self.assertEqual(users_a, ["会话 A"])
        self.assertEqual(users_b, ["会话 B"])


class ChatStreamDisconnectTest(TestCase):
    """客户端中途断开：后端要发现、要停下、历史不能留残。

    模拟断开的方式：拿到视图返回的那个生成器，直接 close()。
    这正是 runserver 下 wsgiref 在写 socket 失败时做的事。

    这是 runserver 下真实会发生的路径（wsgiref 吞掉 BrokenPipe，不关闭生成器），
    以前完全没有覆盖：断开后 run_agent 照跑，历史里留下"有 tool_calls 却没有
    工具结果"的 assistant 消息，下一轮请求直接 400。
    """

    def _open_stream(self):
        """直接调用视图，返回它交给 StreamingHttpResponse 的那个生成器。

        不走 self.client：响应的 streaming_content 会被包成 map，map 没有 close()。
        对生成器调用 close()，等价于服务器写 socket 失败时对响应迭代器做的事。
        """
        from django.test import RequestFactory

        request = RequestFactory().post(
            "/chat/stream",
            data=json.dumps({"session_id": "s1", "message": "嗨"}),
            content_type="application/json",
        )
        captured = {}
        real_class = stream.StreamingHttpResponse

        class Capture(real_class):
            def __init__(self, streaming_content, *args, **kwargs):
                captured["gen"] = streaming_content
                super().__init__(streaming_content, *args, **kwargs)

        with patch("chat.views.stream.StreamingHttpResponse", Capture):
            views.chat_stream(request)
        return captured["gen"]

    def _post_stream(self):
        with patch("chat.views.stream.run_agent") as fake_agent, \
                patch("chat.views.stream.run_planned", plain_planner), patch("chat.views.stream.MCPHub"):
            fake_agent.return_value = iter([{"type": "done", "content": "ok"}])
            resp = self.client.post(
                "/chat/stream",
                data=json.dumps({"session_id": "s1", "message": "嗨"}),
                content_type="application/json",
            )
            b"".join(resp.streaming_content)
            return fake_agent

    def test_run_agent_runs_with_a_cancel_event(self):
        """视图必须把一个 threading.Event 传给 run_agent——这是取消的唯一通道。"""
        import threading

        fake_agent = self._post_stream()
        cancel = fake_agent.call_args.kwargs["cancel"]
        self.assertIsInstance(cancel, threading.Event)

    def test_heartbeat_is_emitted_while_model_is_silent(self):
        """模型沉默超过心跳间隔时，流里要有 SSE 注释行：它既是保活，也是断开探测。"""
        import threading
        import time

        def slow_agent(*args, **kwargs):
            yield {"type": "text_delta", "content": "开"}
            time.sleep(2.5)  # 比心跳间隔长：期间应当写出心跳
            yield {"type": "done", "content": "开头"}

        with patch("chat.views.stream.run_agent", slow_agent), \
                patch("chat.views.stream.run_planned", plain_planner), patch("chat.views.stream.MCPHub"):
            resp = self.client.post(
                "/chat/stream",
                data=json.dumps({"session_id": "s1", "message": "嗨"}),
                content_type="application/json",
            )
            chunks = list(resp.streaming_content)

        text = b"".join(chunks).decode()
        self.assertGreaterEqual(text.count(": keep-alive"), 2, text)
        self.assertIn('"type": "done"', text, "心跳不能影响正常事件的送达")

    def test_cancel_event_is_set_when_client_disconnects(self):
        """客户端断开（不再读流）：cancel 被置位，run_agent 收到后停下。"""
        import threading

        seen = {}

        def agent(messages, llm_config, mcp_hub=None, cancel=None, approvals=None, **kwargs):
            seen["cancel"] = cancel
            yield {"type": "text_delta", "content": "半句"}
            # 模拟"模型还在想"：一直等到被取消
            cancel.wait(timeout=5)
            seen["woke"] = True
            yield {"type": "cancelled", "content": "半句"}

        with patch("chat.views.stream.run_agent", agent), \
                patch("chat.views.stream.run_planned", plain_planner), patch("chat.views.stream.MCPHub"):
            resp = self.client.post(
                "/chat/stream",
                data=json.dumps({"session_id": "s1", "message": "嗨"}),
                content_type="application/json",
            )
            stream = self._open_stream()
            first = next(stream)  # 读到半句就断开：不再读、否则直到 done 才会断
            stream.close()

        self.assertIn("text_delta", first)
        self.assertTrue(seen["cancel"].is_set())
        self.assertTrue(seen.get("woke"), "run_agent 必须被立刻唤醒，而不是跑完为止")

    def test_disconnect_persists_partial_answer_and_keeps_history_consistent(self):
        """断开后：半截回答落库；没执行的工具补占位结果，历史自洽。"""
        def agent(messages, llm_config, mcp_hub=None, cancel=None, approvals=None, **kwargs):
            assistant = {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "calculate", "arguments": "{}"}},
                {"id": "c2", "type": "function", "function": {"name": "calculate", "arguments": "{}"}},
            ]}
            yield {"type": "message", "message": assistant}
            yield {"type": "message", "message": {"role": "tool", "tool_call_id": "c1", "content": "42"}}
            # 之后模型沉默：客户端在这期间断开，run_agent 被唤醒后补上第二条结果
            cancel.wait(timeout=5)
            yield {"type": "message", "message": {"role": "tool", "tool_call_id": "c2", "content": "（已取消：该工具未执行）"}}
            yield {"type": "cancelled", "content": ""}

        with patch("chat.views.stream.run_agent", agent), \
                patch("chat.views.stream.run_planned", plain_planner), patch("chat.views.stream.MCPHub"):
            stream = self._open_stream()
            for chunk in stream:
                if '"tool_call_id": "c1"' in chunk:
                    break
            stream.close()  # 客户端断开

        payloads = [m.payload for m in ChatMessage.objects.filter(session_id="s1").order_by("created_at")]
        roles = [p["role"] for p in payloads]
        self.assertEqual(roles, ["user", "assistant", "tool", "tool"])
        tool_ids = {p["tool_call_id"] for p in payloads if p["role"] == "tool"}
        self.assertEqual(tool_ids, {"c1", "c2"}, "assistant 的每个 tool_call 都要有结果")
        self.assertIn("已取消", payloads[-1]["content"])

    def test_worker_crash_becomes_an_error_event(self):
        """工作线程里的异常到不了请求线程：必须转成 error 事件，而不是让流挂住。"""
        def boom(*args, **kwargs):
            yield {"type": "text_delta", "content": "x"}
            raise RuntimeError("炸了")

        with patch("chat.views.stream.run_agent", boom), \
                patch("chat.views.stream.run_planned", plain_planner), patch("chat.views.stream.MCPHub"):
            resp = self.client.post(
                "/chat/stream",
                data=json.dumps({"session_id": "s1", "message": "嗨"}),
                content_type="application/json",
            )
            text = b"".join(resp.streaming_content).decode()

        self.assertIn('"type": "error"', text)
        self.assertIn("服务端日志", text)


class DisconnectProbeTest(TestCase):
    """chat.disconnect：判断请求方是否已断开。

    用真实 socket 对验证。runserver 的 wsgiref 在客户端断开时既不关闭响应
    迭代器也不抛异常，写 socket 也探测不出来（心跳进内核缓冲区照样"成功"），
    只有读才能立刻看出断开——这个模块就是那条"读"。
    """

    def _pair(self):
        import socket

        server, client = socket.socketpair()
        self.addCleanup(server.close)
        self.addCleanup(client.close)
        return server, client

    def test_connected_client_is_not_disconnected(self):
        _, client = self._pair()
        self.assertFalse(disconnect.client_disconnected({disconnect.SOCKET_KEY: client}))

    def test_peer_close_is_detected(self):
        """对端正常关闭：recv 返回空字节（EOF）。"""
        import socket

        server, client = self._pair()
        client.shutdown(socket.SHUT_WR)
        self.assertTrue(disconnect.client_disconnected({disconnect.SOCKET_KEY: server}))

    def test_reset_connection_is_detected(self):
        """对端异常断开（RST）：recv 抛 ConnectionResetError。"""
        import socket

        server, client = self._pair()
        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
        client.close()
        self.assertTrue(disconnect.client_disconnected({disconnect.SOCKET_KEY: server}))

    def test_probe_does_not_consume_pending_data_and_restores_blocking(self):
        """探测不能偷吃数据：窥视到的字节要留在缓冲区里，之后仍能完整读到。"""
        import socket

        x, y = socket.socketpair()
        self.addCleanup(x.close)
        self.addCleanup(y.close)
        y.sendall(b"hello")
        self.assertFalse(disconnect.client_disconnected({disconnect.SOCKET_KEY: x}), "有数据不等于断开")
        self.assertTrue(x.getblocking(), "探测后要恢复阻塞模式")
        self.assertEqual(x.recv(5), b"hello")

    def test_missing_socket_is_treated_as_connected(self):
        """其他 WSGI 服务器的 environ 里没有 socket：当作仍连接，交给心跳去判断。"""
        self.assertFalse(disconnect.client_disconnected({}))
        self.assertFalse(disconnect.client_disconnected(None))

    def test_patch_exposes_socket_and_is_idempotent(self):
        from django.core.servers.basehttp import WSGIRequestHandler

        disconnect.install()
        disconnect.install()  # 重复安装不应再包一层
        self.assertTrue(getattr(WSGIRequestHandler.get_environ, "_exposes_socket", False))


class SessionMigrationBackfillTest(TestCase):
    """回填逻辑本身在迁移里跑过一次，这里只验证「无会话但有消息」时列表不会丢数据。"""

    def test_orphan_messages_still_have_a_session_row_created_on_stream(self):
        # 模拟旧版本遗留：只有消息，没有 ChatSession
        ChatMessage.objects.create(
            session_id="legacy", role="user", payload={"role": "user", "content": "旧消息"}
        )
        with patch("chat.views.stream.run_agent") as fake_agent, \
                patch("chat.views.stream.run_planned", plain_planner), patch("chat.views.stream.MCPHub"):
            fake_agent.return_value = iter([{"type": "done", "content": "ok"}])
            resp = self.client.post(
                "/chat/stream",
                data=json.dumps({"session_id": "legacy", "message": "新消息"}),
                content_type="application/json",
            )
            b"".join(resp.streaming_content)

        session = ChatSession.objects.get(session_id="legacy")
        self.assertEqual(session.first_user_text(), "旧消息")  # 标题取最早的一条，而不是"新消息"



class MCPPanelApiTest(TestCase):
    """管理页 /mcp 依赖的几个接口：内置目录、启停、状态探测、按名测试。

    文件配置固定为"不存在"，避免测试时连到项目根目录的真实 mcp.json。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fs_root = Path(self.tmp.name)
        (self.fs_root / "a.txt").write_text("hello", encoding="utf-8")

        patcher = patch("agent_engine.mcp.config.CONFIG_PATH", Path(self.tmp.name) / "none.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _add_filesystem(self, name="filesystem", with_env=True):
        payload = {
            "name": name,
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-m", "agent_engine.mcp.servers.fs"],
            "cwd": str(PROJECT_ROOT),
        }
        if with_env:
            payload["env"] = {"MCP_FS_ROOT": str(self.fs_root)}
        resp = self.client.post(
            "/chat/mcp/save",
            data=json.dumps(payload),
            content_type="application/json",
        )
        return resp

    def test_builtin_catalog(self):
        resp = self.client.get("/chat/mcp/builtin")
        self.assertEqual(resp.status_code, 200)
        items = {b["name"]: b for b in resp.json()["builtins"]}
        self.assertEqual(set(items), {"filesystem", "sqlite"})
        self.assertFalse(items["filesystem"]["installed"])
        # 默认库只在容器里有 askdb 样例库时自动填入；干净克隆里可能是空 dict，
        # 所以这里断言工具清单与 env 的类型，而不是假设某个路径一定存在
        self.assertEqual(set(items["sqlite"]["tools"]), {"list_tables", "describe_table", "query"})
        self.assertIsInstance(items["sqlite"]["env"], dict)

    def test_builtin_marks_installed_after_add(self):
        self._add_filesystem()
        resp = self.client.get("/chat/mcp/builtin")
        items = {b["name"]: b for b in resp.json()["builtins"]}
        self.assertTrue(items["filesystem"]["installed"])

    def test_save_preserves_env_when_omitted(self):
        self._add_filesystem()
        # 编辑时回显不含 env，留空应当保留原环境变量而不是清空
        self._add_filesystem(with_env=False)
        row = MCPServerConfig.objects.get(name="filesystem")
        self.assertEqual(row.env, {"MCP_FS_ROOT": str(self.fs_root)})

    def test_toggle_disables_and_enables(self):
        self._add_filesystem()
        resp = self.client.post(
            "/chat/mcp/toggle",
            data=json.dumps({"name": "filesystem", "enabled": False}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(MCPServerConfig.objects.get(name="filesystem").enabled)

        # 停用后不再出现在状态探测里
        status = self.client.get("/chat/mcp/status").json()["servers"]
        self.assertEqual(status, [])

        self.client.post(
            "/chat/mcp/toggle",
            data=json.dumps({"name": "filesystem", "enabled": True}),
            content_type="application/json",
        )
        self.assertTrue(MCPServerConfig.objects.get(name="filesystem").enabled)

    def test_toggle_missing_is_404(self):
        resp = self.client.post(
            "/chat/mcp/toggle",
            data=json.dumps({"name": "nope", "enabled": False}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 404)

    def test_status_reports_tools(self):
        self._add_filesystem()
        resp = self.client.get("/chat/mcp/status")
        self.assertEqual(resp.status_code, 200)
        servers = resp.json()["servers"]
        self.assertEqual(len(servers), 1)
        item = servers[0]
        self.assertTrue(item["ok"], item.get("error"))
        self.assertEqual({t["name"] for t in item["tools"]}, {"list_files", "read_text", "write_text", "search_text"})
        self.assertGreaterEqual(item["elapsed_ms"], 0)

    def test_test_stored_uses_saved_env(self):
        self._add_filesystem()
        resp = self.client.post(
            "/chat/mcp/test-stored",
            data=json.dumps({"name": "filesystem"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["ok"], data.get("error"))
        self.assertEqual(len(data["tools"]), 4)

    def test_status_reports_failure_without_raising(self):
        payload = {
            "name": "broken",
            "transport": "stdio",
            "command": "/no/such/binary",
        }
        self.client.post("/chat/mcp/save", data=json.dumps(payload), content_type="application/json")
        servers = self.client.get("/chat/mcp/status").json()["servers"]
        self.assertEqual(len(servers), 1)
        self.assertFalse(servers[0]["ok"])
        self.assertIn("连接失败", servers[0]["error"])

    def test_delete_file_server_is_404(self):
        resp = self.client.post(
            "/chat/mcp/delete",
            data=json.dumps({"name": "from-mcp-json"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 404)


class MCPStaleConfigTest(TestCase):
    """仓库改名/搬家后，存量 MCP 配置里的绝对路径会失效。

    这是真实事故的回归测试：项目包从 agent_ybh 改名 glassbox 后，
    数据库里的 cwd 与 MCP_FS_ROOT 全部指向旧目录，两个服务都起不来，
    而界面上只显示一条 FileNotFoundError，看不出是"该重新同步了"。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch("agent_engine.mcp.config.CONFIG_PATH", Path(self.tmp.name) / "none.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _save(self, payload):
        return self.client.post("/chat/mcp/save",
                                data=json.dumps(payload),
                                content_type="application/json")

    def _builtin(self, name="filesystem"):
        items = {b["name"]: b for b in self.client.get("/chat/mcp/builtin").json()["builtins"]}
        return items[name]

    def test_save_rejects_nonexistent_cwd(self):
        """不存在的 cwd 要在保存时就拦下，不能存进去等连接时才炸。"""
        resp = self._save({
            "name": "ghost",
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-m", "agent_engine.mcp.servers.fs"],
            "cwd": "/definitely/not/a/real/directory",
        })
        self.assertEqual(resp.status_code, 400)
        self.assertIn("工作目录不存在", resp.json()["error"])
        self.assertFalse(MCPServerConfig.objects.filter(name="ghost").exists())

    def test_save_allows_empty_cwd(self):
        """空的 cwd 是合法的（继承当前进程工作目录），不能一刀切拦掉。"""
        resp = self._save({
            "name": "nocwd",
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-m", "agent_engine.mcp.servers.fs"],
        })
        self.assertEqual(resp.status_code, 200)

    def test_builtin_is_stale_when_saved_config_differs(self):
        """手工塞一条旧路径（模拟改名前的快照），内置卡片应报「配置已过期」。"""
        MCPServerConfig.objects.create(
            name="filesystem", transport="stdio", command=sys.executable,
            args=["-m", "agent_engine.mcp.servers.fs"],
            cwd="/Volumes/old/agent_ybh",
            env={"MCP_FS_ROOT": "/Volumes/old/agent_ybh/workspace"},
        )
        self.assertTrue(self._builtin()["stale"])

    def test_builtin_is_not_stale_when_in_sync(self):
        """与内置定义一致时不该提示过期，否则按钮一直在闪。"""
        builtin = self._builtin()
        MCPServerConfig.objects.create(
            name="filesystem", transport="stdio", command=sys.executable,
            args=builtin["args"], cwd=builtin["cwd"], env=builtin["env"],
        )
        self.assertFalse(self._builtin()["stale"])

    def test_refresh_builtin_overwrites_stale_fields(self):
        """走一次 save（即前端「更新配置」）后，cwd 与 env 都应被修正。"""
        MCPServerConfig.objects.create(
            name="filesystem", transport="stdio", command=sys.executable,
            args=["-m", "agent_engine.mcp.servers.fs"],
            cwd="/Volumes/old/agent_ybh",
            env={"MCP_FS_ROOT": "/Volumes/old/agent_ybh/workspace"},
        )
        self.assertTrue(self._builtin()["stale"])

        builtin = self._builtin()
        resp = self._save({
            "name": "filesystem",
            "transport": "stdio",
            "command": builtin["command"],
            "args": builtin["args"],
            "cwd": builtin["cwd"],
            "env": builtin["env"],
        })
        self.assertEqual(resp.status_code, 200)

        row = MCPServerConfig.objects.get(name="filesystem")
        self.assertEqual(row.cwd, builtin["cwd"])
        self.assertEqual(row.env, builtin["env"])
        self.assertFalse(self._builtin()["stale"], "更新后不应再报过期")

    def test_builtin_not_installed_is_not_stale(self):
        """没装过的内置服务谈不上过期——按钮本来就是「添加」。"""
        self.assertFalse(self._builtin()["installed"])
        self.assertFalse(self._builtin()["stale"])


class ToolsEndpointTest(TestCase):
    """GET /chat/tools —— 设置面板「可用工具」的数据源。

    这里有个很隐蔽的顺序问题：load_skill 不是 @tool 写在 tools.py 里的，
    而是由 agent._ensure_skills() 在运行时注册。端点若直接用
    build_tools_schema()，冷启动（还没聊过天）时列表就少一个工具，
    聊过一次之后又多出来——看上去像"刷新一下数量变了"。

    tests/engine/test_skills.py 里那条同类断言抓不到它：它走的是 run_agent 路径，
    而 run_agent 内部必然已注册。
    """

    def _reset_skills(self):
        """把进程状态还原成真正的冷启动。

        _ensure_skills() 有全局 _SKILLS_READY 标志，注册表也是进程级的。
        每个测试不重置的话，前一个测试注册过的 load_skill 会让后一个
        "捡现成"，冷启动就测不出来了。
        """
        import agent_engine.graph.react as agent_mod
        import agent_engine.tools.registry as tools_mod
        agent_mod._SKILLS_READY = False
        tools_mod.TOOL_REGISTRY.pop("load_skill", None)

    def tearDown(self):
        # 别把重置过的状态留给别的测试类
        self._reset_skills()

    def test_cold_start_includes_load_skill(self):
        self._reset_skills()
        from agent_engine.tools.registry import build_tools_schema
        before = [t["function"]["name"] for t in build_tools_schema()]
        self.assertNotIn("load_skill", before, "前置：确实处于冷启动")

        data = self.client.get("/chat/tools").json()
        names = [t["function"]["name"] for t in data["tools"]]
        self.assertIn("load_skill", names, "冷启动也必须列出 load_skill")
        self.assertEqual(data["local_count"], len(names))

    def test_lists_all_builtin_tools(self):
        self._reset_skills()
        names = [t["function"]["name"] for t in self.client.get("/chat/tools").json()["tools"]]
        for expected in ("calculate", "get_current_time", "write_file", "read_file"):
            self.assertIn(expected, names)

    def test_default_does_not_connect_mcp(self):
        """不带 with_mcp 时不能建立外部连接：列个工具不该起子进程。"""
        data = self.client.get("/chat/tools").json()
        self.assertEqual(data["mcp_count"], 0)
        self.assertEqual(data["mcp_errors"], {})

    def test_with_mcp_merges_remote_tools(self):
        import sys as _sys
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            patcher = patch("agent_engine.mcp.config.CONFIG_PATH", Path(tmp) / "none.json")
            patcher.start()
            self.addCleanup(patcher.stop)

            self.client.post("/chat/mcp/save", data=json.dumps({
                "name": "filesystem",
                "transport": "stdio",
                "command": _sys.executable,
                "args": ["-m", "agent_engine.mcp.servers.fs"],
                "cwd": str(PROJECT_ROOT),
                "env": {"MCP_FS_ROOT": tmp},
            }), content_type="application/json")

            data = self.client.get("/chat/tools?with_mcp=1").json()

        names = [t["function"]["name"] for t in data["tools"]]
        self.assertEqual(data["mcp_count"], 4, data.get("mcp_errors"))
        self.assertIn("filesystem__list_files", names)
        # 本地工具仍在，两类合并在同一个列表里
        self.assertIn("calculate", names)
        self.assertIn("load_skill", names)

    def test_schema_exposes_parameters(self):
        """前端要把参数 schema 展开给人看，字段不能缺。"""
        tools = self.client.get("/chat/tools").json()["tools"]
        calc = next(t for t in tools if t["function"]["name"] == "calculate")
        params = calc["function"]["parameters"]
        self.assertEqual(params["type"], "object")
        self.assertIn("expression", params["properties"])
        self.assertEqual(params["required"], ["expression"])
        self.assertTrue(calc["function"]["description"])


class ArchitectureDataTest(TestCase):
    """架构图数据的一致性校验。

    这张图的价值是"方便更新"，所以更新后必须能自动发现断链：
    节点 id 重复、连线指向不存在的节点、引用的文件不存在，都会在这里失败。
    """

    def test_page_renders(self):
        resp = self.client.get("/architecture")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "功能架构")

    def test_data_endpoint_shape(self):
        resp = self.client.get("/architecture/data")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        for key in ("layers", "nodes", "edges", "features", "flow", "mcp_paths"):
            self.assertIn(key, data)
            self.assertTrue(data[key])
        self.assertIn("repo_url", data)
        self.assertEqual(data["source"], "agent_engine/architecture.py")

    def test_validation_passes(self):
        self.assertEqual(architecture.validate(), [])

    def test_node_ids_unique(self):
        ids = [node["id"] for node in architecture.NODES]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_node_has_layer_and_role(self):
        layer_ids = {layer["id"] for layer in architecture.LAYERS}
        for node in architecture.NODES:
            self.assertIn(node["layer"], layer_ids)
            self.assertTrue(node["role"].strip())

    def test_edges_reference_existing_nodes(self):
        ids = {node["id"] for node in architecture.NODES}
        for edge in architecture.EDGES:
            self.assertIn(edge["from"], ids)
            self.assertIn(edge["to"], ids)
