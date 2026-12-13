"""可用工具列表（本地 @tool + 外部 MCP，自动合并）。"""

from django.http import JsonResponse
from agent_engine.graph.react import _ensure_skills
from agent_engine.mcp.config import MCPHub
from agent_engine.tools.registry import build_tools_schema

def tools(request):
    """工具列表由装饰器注册表自动生成，新增 @tool 后前端无需改动。

    ?with_mcp=1 时把外部 MCP 服务的工具也连上列出来（设置面板用），
    默认不连——列工具不该触发建立外部连接。
    """
    # 顺序与 run_agent 保持一致：load_skill 不是 @tool 写在 tools.py 里的，
    # 而是由 _ensure_skills() 在运行时注册。少了这一行，冷启动（还没聊过天）
    # 时列表会比聊过一次之后少一个工具，看起来像是"刷新一下数量变了"。
    _ensure_skills()
    local = build_tools_schema()
    if request.GET.get("with_mcp") != "1":
        return JsonResponse({"tools": local, "local_count": len(local), "mcp_count": 0, "mcp_errors": {}})

    hub = MCPHub(timeout=15.0)
    try:
        remote = hub.connect_all()
    finally:
        hub.close()
    return JsonResponse({
        "tools": local + remote,
        "local_count": len(local),
        "mcp_count": len(remote),
        "mcp_errors": hub.errors,
    })
