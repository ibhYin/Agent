"""页面：聊天首页、MCP 管理页、功能架构图。"""

from django.http import JsonResponse
from django.shortcuts import render
from agent_engine import architecture

def index(request):
    return render(request, "chat/index.html")


def mcp_page(request):
    """独立的 MCP 管理页：比设置里的表单更适合看状态与工具清单。"""
    return render(request, "chat/mcp.html")


def architecture_page(request):
    """功能架构图：数据来自 agent_engine/architecture.py，页面只负责渲染。"""
    return render(request, "chat/architecture.html")


def architecture_data(request):
    return JsonResponse(architecture.as_dict(), json_dumps_params={"ensure_ascii": False})
