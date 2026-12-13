"""MCP 服务端反向确认（elicitation）的测试：能力可以不用，但不能没有。

覆盖三条路径：
1. 客户端声明 elicitation 能力：dangerous 工具执行前发确认请求——
   accept 放行执行、decline/cancel 拒绝并把拒绝作为错误内容回传
2. 客户端不支持 elicitation：静默放行，行为与从前完全一致（降级）
3. 普通（非 dangerous）工具：即使客户端支持也不弹确认
4. 注册表标记：@tool(dangerous=True) 的元数据与 common.make_toolbox 对齐

跑法：
    python -m unittest tests.engine.test_elicitation -v
"""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from mcp import types

from agent_engine.mcp.server import _make_handlers
from agent_engine.mcp.servers.common import make_toolbox
from agent_engine.tools.registry import TOOL_REGISTRY


def _ctx(elicitation_supported: bool, elicit_result=None):
    """构造带 mock session 的 ServerRequestContext 替身。"""
    session = MagicMock()
    caps = MagicMock()
    caps.elicitation = object() if elicitation_supported else None
    session.client_capabilities = caps
    if elicitation_supported:
        session.elicit_form = AsyncMock(return_value=elicit_result)
    ctx = MagicMock()
    ctx.session = session
    return ctx


def _accept():
    return types.ElicitResult(action="accept", content={"confirm": True})


def _decline(action="decline"):
    return types.ElicitResult(action=action, content=None)


def _registry(dangerous=False):
    reg = {}
    reg["safe_tool"] = (lambda **kw: "ok", {"requires_confirmation": False, "dangerous": False})
    reg["risky_tool"] = (lambda **kw: "done", {"requires_confirmation": False, "dangerous": dangerous})
    return reg


class ElicitationTest(unittest.TestCase):
    def _call(self, registry, ctx, name="risky_tool"):
        _list_tools, call_tool = _make_handlers(registry)
        params = MagicMock()
        params.name = name
        params.arguments = {"path": "x.txt"}
        return asyncio.run(call_tool(ctx, params))

    def test_accept_then_execute(self):
        ctx = _ctx(True, _accept())
        result = self._call(_registry(dangerous=True), ctx)
        self.assertFalse(result.is_error)
        self.assertEqual(result.content[0].text, "done")
        # 确认请求真的发出去了，且带了工具名与参数
        msg = ctx.session.elicit_form.call_args.kwargs["message"]
        self.assertIn("risky_tool", msg)
        self.assertIn("x.txt", msg)

    def test_decline_blocks_execution(self):
        ctx = _ctx(True, _decline("decline"))
        result = self._call(_registry(dangerous=True), ctx)
        self.assertTrue(result.is_error)
        self.assertIn("拒绝", result.content[0].text)
        ctx.session.elicit_form.assert_awaited_once()

    def test_cancel_blocks_execution(self):
        ctx = _ctx(True, _decline("cancel"))
        result = self._call(_registry(dangerous=True), ctx)
        self.assertTrue(result.is_error)

    def test_accept_without_checkbox_blocks(self):
        """accept 但没勾确认框：不算同意。"""
        ctx = _ctx(True, types.ElicitResult(action="accept", content={}))
        result = self._call(_registry(dangerous=True), ctx)
        self.assertTrue(result.is_error)

    def test_no_capability_passes_through(self):
        """客户端不支持 elicitation：静默放行（降级），不弹确认。"""
        ctx = _ctx(False)
        result = self._call(_registry(dangerous=True), ctx)
        self.assertFalse(result.is_error)
        self.assertEqual(result.content[0].text, "done")
        ctx.session.elicit_form.assert_not_called()

    def test_non_dangerous_tool_no_confirmation(self):
        """普通工具即使客户端支持也不弹确认。"""
        ctx = _ctx(True, _accept())
        result = self._call(_registry(dangerous=False), ctx)
        self.assertFalse(result.is_error)
        ctx.session.elicit_form.assert_not_called()

    def test_elicitation_failure_blocks(self):
        """确认通道坏了按拒绝处理，不悄悄放行。"""
        ctx = _ctx(True)
        ctx.session.elicit_form = AsyncMock(side_effect=ConnectionError("断线"))
        result = self._call(_registry(dangerous=True), ctx)
        self.assertTrue(result.is_error)
        self.assertIn("未执行", result.content[0].text)


class DangerousFlagTest(unittest.TestCase):
    def test_write_file_marked_dangerous(self):
        _, meta = TOOL_REGISTRY["write_file"]
        self.assertTrue(meta["dangerous"])
        self.assertTrue(meta["requires_confirmation"])

    def test_readonly_not_dangerous(self):
        _, meta = TOOL_REGISTRY["calculate"]
        self.assertFalse(meta["dangerous"])

    def test_common_toolbox_supports_dangerous(self):
        """本地 MCP 服务的 toolbox 与主注册表同一套标记语义。"""
        reg, tool = make_toolbox()

        @tool(dangerous=True, requires_confirmation=True)
        def write_something(path: str) -> str:
            return path

        @tool
        def read_something(path: str) -> str:
            return path

        self.assertTrue(reg["write_something"][1]["dangerous"])
        self.assertFalse(reg["read_something"][1]["dangerous"])


if __name__ == "__main__":
    unittest.main()
