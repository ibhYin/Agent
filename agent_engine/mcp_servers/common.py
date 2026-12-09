"""本地 MCP 服务的共用小工具。"""
from pathlib import Path

# agent_engine/mcp_servers/common.py -> 项目根目录（GlassBox/）
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def make_toolbox():
    """返回 (注册表, 装饰器)。

    每个本地 MCP 服务各自维护一份注册表，避免和主 agent 的全局工具混在一起。
    装饰器支持与主注册表相同的标记参数（requires_confirmation / dangerous），
    值存进注册表的元数据元组，mcp_server 的确认环节按同一套规则读取。
    """
    registry: dict[str, tuple] = {}

    def tool(func=None, *, requires_confirmation: bool = False, dangerous: bool = False):
        def register(f):
            registry[f.__name__] = (f, {
                "requires_confirmation": bool(requires_confirmation),
                "dangerous": bool(dangerous),
            })
            return f
        return register(func) if func is not None else register

    return registry, tool
