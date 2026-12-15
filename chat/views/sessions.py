"""会话与历史：列表、新建、改名、删除，加载历史消息（附上那一轮的计划）。"""
import uuid

from fastapi import APIRouter, Body, Request
from sqlalchemy import delete, select, update

from ..db import session_scope
from ..models import AgentRun, ChatCompaction, ChatMessage, ChatSession
from .responses import json_response

router = APIRouter()


@router.get("/chat/history")
async def history(request: Request, session_id: str = ""):
    with session_scope() as s:
        rows = list(s.scalars(
            select(ChatMessage).where(ChatMessage.session_id == session_id)
            .order_by(ChatMessage.created_at)))
        session = s.scalars(
            select(ChatSession).where(ChatSession.session_id == session_id)).first()
        planned = s.scalars(
            select(AgentRun)
            .where(AgentRun.session_id == session_id,
                   AgentRun.checkpoint["plan"].is_not(None))
            .order_by(AgentRun.created_at)).all()
    return json_response({
        "messages": _with_plans(rows, planned),
        "orchestration": session.orchestration if session else "auto",
    })


def _with_plans(rows: list, planned: list) -> list[dict]:
    """历史消息（payload 的副本）+ 每条用户消息那一轮的计划快照。

    计划不存消息本体：它是那次运行的产物，存在 AgentRun.checkpoint.plan 里。
    这里按时间对回每条用户消息（取它之后开始的那次带计划的运行），只加在接口
    返回里，不写回 ChatMessage——私有字段进了 payload 会被原样发给模型接口。
    """
    messages, turns, times = [], [], []
    for row in rows:
        payload = dict(row.payload) if isinstance(row.payload, dict) else row.payload
        messages.append(payload)
        if isinstance(payload, dict) and payload.get("role") == "user":
            turns.append(payload)
            times.append(row.created_at)
    # 一次遍历把运行分给各轮：runs 按时间升序，归到"它开始前最后一条"用户消息
    index = 0
    for run in planned:
        plan = (run.checkpoint or {}).get("plan") or {}
        while index < len(turns) and times[index] <= run.created_at:
            index += 1
        if index and plan.get("steps"):
            turns[index - 1]["plan"] = plan
    return messages


def _session_dict(session: ChatSession) -> dict:
    return {
        "session_id": session.session_id,
        "title": session.title or session.first_user_text()[:80] or "新对话",
        "message_count": session.message_count(),
        # 一轮 = 一条用户消息（内部还有 assistant/tool 消息，直接数会显得很多）
        "turn_count": _turn_count(session.session_id),
        "created_at": session.created_at.isoformat(),
        "updated_at": session.updated_at.isoformat(),
    }


def _turn_count(session_id: str) -> int:
    from sqlalchemy import func
    with session_scope() as s:
        return s.scalar(
            select(func.count()).select_from(ChatMessage)
            .where(ChatMessage.session_id == session_id,
                   ChatMessage.role == "user")) or 0


@router.get("/chat/sessions")
async def sessions(request: Request):
    """会话列表，最近活跃的在前。"""
    with session_scope() as s:
        rows = list(s.scalars(
            select(ChatSession).order_by(ChatSession.updated_at.desc())))
    return json_response({"sessions": [_session_dict(s) for s in rows]})


@router.post("/chat/sessions/create")
async def session_create(request: Request, data: dict = Body(default={})):
    title = str(data.get("title", "")).strip()[:80]
    with session_scope() as s:
        session = ChatSession(session_id=uuid.uuid4().hex, title=title)
        s.add(session)
        s.flush()
    return json_response({"ok": True, "session": _session_dict(session)})


@router.post("/chat/sessions/rename")
async def session_rename(request: Request, data: dict = Body(default={})):
    session_id = str(data.get("session_id", "")).strip()
    title = str(data.get("title", "")).strip()[:80]
    if not session_id:
        return json_response({"error": "缺少 session_id"}, status_code=400)

    with session_scope() as s:
        updated = s.execute(
            update(ChatSession)
            .where(ChatSession.session_id == session_id)
            .values(title=title)).rowcount
    if not updated:
        return json_response({"error": "会话不存在"}, status_code=404)
    return json_response({"ok": True})


@router.post("/chat/sessions/delete")
async def session_delete(request: Request, data: dict = Body(default={})):
    session_id = str(data.get("session_id", "")).strip()
    if not session_id:
        return json_response({"error": "缺少 session_id"}, status_code=400)

    with session_scope() as s:
        for model in (ChatSession, ChatMessage, ChatCompaction):
            s.execute(delete(model)
                      .where(model.session_id == session_id))
    return json_response({"ok": True})
