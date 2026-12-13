"""用户确认一次待执行的工具调用。"""

import json
import logging
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from glassbox.logging_kit import update_log_context

from .stream import _approval_coordinators
from .stream import _approval_lock
from .common import _json_body

logger = logging.getLogger(__name__)

# 本地学习项目用 @csrf_exempt 简化（前端无需处理 token）；
# 生产环境应删除该装饰器，并在前端通过 {% csrf_token %} + X-CSRFToken 头校验。
@csrf_exempt
def approve_tool(request):
    """用户对一次待确认的工具调用做出决策。

    POST /chat/approve  {"approval_token": "...", "approved": true|false}
    前端从 approval_required 事件里拿到 token；approved=false（或字段缺失）
    一律按拒绝处理——这个端点的默认值必须是"不执行"。
    """
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = _json_body(request)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    token = str(data.get("approval_token", "")).strip()
    if not token:
        return JsonResponse({"error": "缺少 approval_token"}, status=400)
    approved = bool(data.get("approved", False))

    # session_id 只用来定位协调器，决策本身凭 token：token 不认识就直接拒绝，
    # 不给"猜 session 碰运气"留口子
    session_id = str(data.get("session_id", ""))[:64].strip()
    update_log_context(session_id=session_id)
    with _approval_lock:
        coordinator = _approval_coordinators.get(session_id)
    if coordinator is None:
        return JsonResponse({"error": "没有正在等待确认的对话流"}, status=404)

    decision = coordinator.peek(token)
    resolved = coordinator.resolve(token, approved)
    if not resolved:
        return JsonResponse({"error": "确认请求不存在或已处理（可能已超时）"}, status=404)
    # 决策日志：带工具名与结果（拒绝算 WARNING），参数正文不记
    tool_name = decision.tool_name if decision else "-"
    logger.log(logging.INFO if approved else logging.WARNING,
               "工具确认: %s -> %s", tool_name, "批准" if approved else "拒绝",
               extra={"event": "approval_decision", "tool": tool_name,
                      "approved": approved,
                      "source": decision.source if decision else "-"})
    return JsonResponse({"ok": True, "approved": approved})
