"""页面路由：聊天首页、MCP 管理页、功能架构图。"""
from fastapi import APIRouter, Request

from agent_engine import architecture
from glassbox.templating import templates
from .responses import json_response

router = APIRouter()


@router.get("/")
async def index(request: Request):
    return templates.TemplateResponse(request=request, name="chat/index.html")


@router.get("/mcp")
async def mcp_page(request: Request):
    """独立的 MCP 管理页：比设置里的表单更适合看状态与工具清单。"""
    return templates.TemplateResponse(request=request, name="chat/mcp.html")


@router.get("/architecture")
async def architecture_page(request: Request):
    """功能架构图：数据来自 agent_engine/architecture.py，页面只负责渲染。"""
    return templates.TemplateResponse(request=request, name="chat/architecture.html")


@router.get("/architecture/data")
async def architecture_data(request: Request):
    return json_response(architecture.as_dict(), ensure_ascii=False)
