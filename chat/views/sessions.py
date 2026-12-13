"""会话与历史：列表、新建、改名、删除，加载历史消息（附上那一轮的计划）。"""

import json
import uuid
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from ..models import AgentRun, ChatCompaction, ChatMessage, ChatSession

from .common import _json_body

def history(request):
    session_id = request.GET.get("session_id", "")
    rows = list(ChatMessage.objects.filter(session_id=session_id))
    session = ChatSession.objects.filter(session_id=session_id).first()
    return JsonResponse({
        "messages": _with_plans(session_id, rows),
        "orchestration": session.orchestration if session else "auto",
    })


def _with_plans(session_id: str, rows: list) -> list[dict]:
    """历史消息（payload 的副本）+ 每条用户消息那一轮的计划快照。

    计划不存消息本体：它是那次运行的产物，存在 AgentRun.checkpoint.plan 里。
    这里按时间对回每条用户消息（取它之后开始的那次带计划的运行），只加在接口
    返回里，不写回 ChatMessage——私有字段进了 payload 会被原样发给模型接口。
    """
    planned = AgentRun.objects.filter(
        session_id=session_id, checkpoint__plan__isnull=False).order_by("created_at")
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
        "turn_count": ChatMessage.objects.filter(session_id=session.session_id, role="user").count(),
        "created_at": session.created_at.isoformat(),
        "updated_at": session.updated_at.isoformat(),
    }


def sessions(request):
    """会话列表，最近活跃的在前。"""
    rows = ChatSession.objects.all()
    return JsonResponse({"sessions": [_session_dict(s) for s in rows]})


# 本地学习项目用 @csrf_exempt 简化；生产环境应改为 token 校验。
@csrf_exempt
def session_create(request):
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = _json_body(request)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    title = str(data.get("title", "")).strip()[:80]
    session = ChatSession.objects.create(session_id=uuid.uuid4().hex, title=title)
    return JsonResponse({"ok": True, "session": _session_dict(session)})


@csrf_exempt
def session_rename(request):
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = _json_body(request)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    session_id = str(data.get("session_id", "")).strip()
    title = str(data.get("title", "")).strip()[:80]
    if not session_id:
        return JsonResponse({"error": "缺少 session_id"}, status=400)

    updated = ChatSession.objects.filter(session_id=session_id).update(title=title)
    if not updated:
        return JsonResponse({"error": "会话不存在"}, status=404)
    return JsonResponse({"ok": True})


@csrf_exempt
def session_delete(request):
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = _json_body(request)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    session_id = str(data.get("session_id", "")).strip()
    if not session_id:
        return JsonResponse({"error": "缺少 session_id"}, status=400)

    ChatSession.objects.filter(session_id=session_id).delete()
    ChatMessage.objects.filter(session_id=session_id).delete()
    ChatCompaction.objects.filter(session_id=session_id).delete()
    return JsonResponse({"ok": True})
