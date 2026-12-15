"""可用工具列表（本地 @tool + 外部 MCP，自动合并）。"""
from fastapi import APIRouter, Request
from sqlalchemy import select

from agent_engine.graph.react import _ensure_skills
from agent_engine.mcp.config import MCPHub, load_specs
from agent_engine.tools.registry import build_tools_schema
from ..models import load_db_specs
from .responses import json_response

router = APIRouter()


@router.get("/chat/tools")
async def tools(request: Request, with_mcp: str = ""):
    """工具列表由装饰器注册表自动生成，新增 @tool 后前端无需改动。

    ?with_mcp=1 时把外部 MCP 服务的工具也连上列出来（设置面板用），
    默认不连——列工具不该触发建立外部连接。
    """
    # 顺序与 run_agent 保持一致：load_skill 不是 @tool 写在 tools.py 里的，
    # 而是由 _ensure_skills() 在运行时注册。少了这一行，冷启动（还没聊过天）
    # 时列表会比聊过一次之后少一个工具，看起来像是"刷新一下数量变了"。
    _ensure_skills()
    local = build_tools_schema()
    if with_mcp != "1":
        return json_response({"tools": local, "local_count": len(local),
                              "mcp_count": 0, "mcp_errors": {}})

    # 数据库配置由宿主读好传入（引擎不感知存储，见 P1 解耦）
    hub = MCPHub(specs=load_specs(db_specs=load_db_specs()), timeout=15.0)
    try:
        remote = hub.connect_all()
    finally:
        hub.close()
    return json_response({
        "tools": local + remote,
        "local_count": len(local),
        "mcp_count": len(remote),
        "mcp_errors": hub.errors,
    })
