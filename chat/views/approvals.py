"""用户确认一次待执行的工具调用。"""
import logging

from fastapi import APIRouter, Body, Request
from glassbox.logging_kit import update_log_context

from .responses import json_response
from .stream import _approval_coordinators
from .stream import _approval_lock

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chat")


@router.post("/approve")
async def approve_tool(request: Request, data: dict = Body(default={})):
    """用户对一次待确认的工具调用做出决策。

    POST /chat/approve  {"approval_token": "...", "approved": true|false}
    前端从 approval_required 事件里拿到 token；approved=false（或字段缺失）
    一律按拒绝处理——这个端点的默认值必须是"不执行"。
    """
    token = str(data.get("approval_token", "")).strip()
    if not token:
        return json_response({"error": "缺少 approval_token"}, status_code=400)
    approved = bool(data.get("approved", False))

    # session_id 只用来定位协调器，决策本身凭 token：token 不认识就直接拒绝，
    # 不给"猜 session 碰运气"留口子
    session_id = str(data.get("session_id", ""))[:64].strip()
    update_log_context(session_id=session_id)
    with _approval_lock:
        coordinator = _approval_coordinators.get(session_id)
    if coordinator is None:
        return json_response({"error": "没有正在等待确认的对话流"}, status_code=404)

    decision = coordinator.peek(token)
    resolved = coordinator.resolve(token, approved)
    if not resolved:
        return json_response({"error": "确认请求不存在或已处理（可能已超时）"}, status_code=404)
    # 决策日志：带工具名与结果（拒绝算 WARNING），参数正文不记
    tool_name = decision.tool_name if decision else "-"
    logger.log(logging.INFO if approved else logging.WARNING,
               "工具确认: %s -> %s", tool_name, "批准" if approved else "拒绝",
               extra={"event": "approval_decision", "tool": tool_name,
                      "approved": approved,
                      "source": decision.source if decision else "-"})
    return json_response({"ok": True, "approved": approved})
