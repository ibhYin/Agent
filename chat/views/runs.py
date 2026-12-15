"""一次运行的中断与恢复：待确认的计划、断点续跑、规划模式。

P3 先迁只读与配置类端点（pending / orchestration）；resume / plan_confirm
返回 SSE，随 P4 与 stream.py 一起迁。
"""
import logging

from fastapi import APIRouter, Body, Request
from sqlalchemy import update

from agent_engine.graph.planner import MODES as ORCHESTRATION_MODES
from ..db import session_scope
from ..models import AgentRun, ChatSession
from .responses import json_response

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/chat/runs/pending")
async def pending_run(request: Request, session_id: str = ""):
    """GET /chat/runs/pending?session_id=...：会话最近一条可恢复的运行。

    前端据此显示「继续执行」按钮。只有当断点仍是会话里"最新的动静"时
    才返回——用户已经开了新一轮的话，旧断点继续跑会把旧回答插到新
    对话中间，语义就乱了（见 AgentRun.resumable_for 的注释）。
    """
    session_id = session_id[:64].strip()
    if not session_id:
        return json_response({"error": "session_id 不能为空"}, status_code=400)
    run = AgentRun.resumable_for(session_id)
    if run is None:
        return json_response({"run": None})
    return json_response({"run": {
        "run_id": run.run_id,
        "state": run.state,
        "iteration": run.iteration,
        # 规划模式：挂着的是一份等确认的计划（按钮文案不同）
        "awaiting_plan": ((run.checkpoint or {}).get("plan") or {}).get("phase") == "confirm",
        "updated_at": run.updated_at.isoformat() if run.updated_at else None,
    }})


@router.post("/chat/orchestration")
async def orchestration_save(request: Request, data: dict = Body(default={})):
    """POST /chat/orchestration {"session_id", "mode": "auto"|"plan"|"off"}：设置会话的规划模式。"""
    session_id = str(data.get("session_id", "")).strip()
    mode = str(data.get("mode", "")).strip()
    if not session_id:
        return json_response({"error": "缺少 session_id"}, status_code=400)
    if mode not in ORCHESTRATION_MODES:
        return json_response({"error": "mode 必须是 auto / plan / off"}, status_code=400)
    with session_scope() as s:
        updated = s.execute(
            update(ChatSession).where(ChatSession.session_id == session_id)
            .values(orchestration=mode)).rowcount
    if not updated:
        return json_response({"error": "会话不存在"}, status_code=404)
    return json_response({"ok": True, "mode": mode})
