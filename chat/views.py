"""端点：
- GET  /                       聊天页面
- GET  /chat/sessions          会话列表（左栏用）
- POST /chat/sessions/create   新建空会话
- POST /chat/sessions/rename   重命名
- POST /chat/sessions/delete   删除会话及其消息
- GET  /chat/history?session_id=...   加载某会话的历史消息
- GET  /chat/tools             可用工具列表（本地 @tool + 外部 MCP，自动合并）
- GET  /chat/config            当前生效的 LLM 配置（不含 key 明文）
- POST /chat/config-save       保存 LLM 配置（key 加密存 DB，空值不覆盖）
- POST /chat/stream            发送一条消息，SSE 流式返回 agent 的全部过程
- POST /chat/approve           用户确认一次待执行的工具调用（凭 approval_token）
- GET  /chat/runs/pending      会话最近一条可恢复的运行（前端"继续执行"按钮用）
- POST /chat/runs/resume       从断点恢复一次被中断的运行（SSE，与 /chat/stream 同构）
- POST /chat/runs/plan-confirm 确认/修改/拒绝一份待确认的计划（SSE，接着执行）
- POST /chat/orchestration     设置会话的规划模式（auto/plan/off）
- GET  /chat/mcp               外部 MCP 服务配置（文件 + 数据库，env 不回显）
- POST /chat/mcp/save          新增或更新一个 MCP 服务
- POST /chat/mcp/delete        删除一个数据库里的 MCP 服务
- POST /chat/mcp/test          试连一个服务并列出它能提供的工具
- GET  /chat/skills            技能列表 + 各自的调用策略（设置面板用）
- POST /chat/skills-mode       设置一个技能的调用策略（both/explicit/off）
"""
import contextvars
import json
import logging
import queue
import threading
import time
import uuid
from pathlib import Path

from django.http import JsonResponse, StreamingHttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from agent_engine import architecture, config
from agent_engine.graph.react import CancelToken, _ensure_skills, get_skill_library, run_agent
from agent_engine.approvals import ApprovalCoordinator
from agent_engine.graph.checkpoint import CHECKPOINT_VERSION, ResumePoint
from agent_engine.mcp.client import MCPClient, MCPServerSpec
from agent_engine.mcp.config import MCPHub, load_file_specs, load_specs
from agent_engine.mcp.servers import builtin_specs
from agent_engine.graph.planner import MODES as ORCHESTRATION_MODES, _normalize_steps, run_planned
from agent_engine.tools.skills import format_explicit_invocation, parse_slash_invocation
from agent_engine.tools.registry import build_tools_schema
from agent_engine.tools.digest import tool_digest

from . import disconnect
from .crypto import decrypt_secret, encrypt_secret
from .history import compaction_info, load_for_model, maybe_compact
from .models import AgentRun, ChatCompaction, ChatMessage, ChatSession, LLMConfig, MCPServerConfig, SkillMode
from glassbox.logging_kit import update_log_context

logger = logging.getLogger(__name__)

# SSE 心跳间隔：请求线程最多这么久就做一次断开探测，并发一条心跳
HEARTBEAT_SECONDS = 1.0

# 工具确认协调器登记表：session_id -> ApprovalCoordinator。
# approve 请求与 chat_stream 是两条独立的 HTTP 连接，靠这张表找到
# "正在等确认的那个流"。聊天流结束时必须摘掉自己（见 event_stream 的 finally）。
_approval_coordinators: dict[str, "ApprovalCoordinator"] = {}
_approval_lock = threading.Lock()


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


# ---------------------------------------------------------------------------
# 会话管理（左栏会话列表）
# ---------------------------------------------------------------------------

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


def _json_body(request):
    """解析 JSON body；空 body 视为 {}，方便"新建会话"这类无参数请求。"""
    if not request.body:
        return {}
    return json.loads(request.body)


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


def skills(request):
    """技能列表 + 各自的调用策略。设置面板的「技能」tab 用。

    与 /chat/tools 同理先调 _ensure_skills()：保证冷启动时技能已扫描、
    load_skill 工具已注册。策略从 SkillMode 表逐个查，没记录 = both。
    """
    _ensure_skills(SkillMode.mode_for)
    items = []
    for s in get_skill_library().load_all():
        items.append({
            "slug": s.slug,
            "name": s.name,
            "description": s.description,
            "when": s.when,
            "mode": SkillMode.mode_for(s.slug),
        })
    return JsonResponse({"skills": items})


@csrf_exempt
def skill_mode_save(request):
    """设置一个技能的调用策略。POST {"slug": "...", "mode": "both"|"explicit"|"off"}"""
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = _json_body(request)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    slug = str(data.get("slug", "")).strip()
    mode = str(data.get("mode", "")).strip()
    if not slug:
        return JsonResponse({"error": "slug 不能为空"}, status=400)
    if mode not in ("both", "explicit", "off"):
        return JsonResponse({"error": "mode 必须是 both / explicit / off"}, status=400)
    # 只允许给已知技能设模式，防手滑拼出永远不生效的孤儿记录
    if get_skill_library().get(slug) is None:
        return JsonResponse({"error": f"没有名为 {slug} 的技能"}, status=404)

    SkillMode.set_mode(slug, mode)
    return JsonResponse({"ok": True, "slug": slug, "mode": mode})


def current_config(request):
    """返回当前生效配置（数据库优先，空值回退 .env）；api_key 只返回是否已配置，绝不回传明文。"""
    db_config = LLMConfig.singleton()
    env_cfg = config.get_config()
    has_db_key = bool(db_config.api_key_encrypted)
    return JsonResponse({
        "base_url": db_config.base_url or env_cfg["base_url"],
        "model": db_config.model or env_cfg["model"],
        "api_key_configured": has_db_key or bool(env_cfg["api_key"]),
        "source": "数据库" if (db_config.base_url or db_config.model or has_db_key) else ".env",
    })


# 本地学习项目用 @csrf_exempt 简化（前端无需处理 token）；
# 生产环境应删除该装饰器，并在前端通过 {% csrf_token %} + X-CSRFToken 头校验。
@csrf_exempt
def config_save(request):
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    db_config = LLMConfig.singleton()
    for field in ("base_url", "model"):
        value = str(data.get(field, "")).strip()
        if value:
            setattr(db_config, field, value)
    api_key = str(data.get("api_key", "")).strip()
    if api_key:  # 留空 = 不修改已保存的 key
        db_config.api_key_encrypted = encrypt_secret(api_key)
    db_config.save()
    return JsonResponse({"ok": True})


def _stream_agent_run(request, *, session_id: str, llm_config: dict,
                      history_messages: list, run_row=None, resume=None,
                      prelude: dict | None = None, skill_mode_resolver=None,
                      mode: str = "auto"):
    """跑一次 run_agent 并以 SSE 转发——chat_stream 与断点恢复共用这套机制。

    chat_stream 只负责"准备一次新对话"（会话/配置/历史/斜杠命令），运行
    机制本身都在这里，两边行为完全一致：

    - run_agent 放到工作线程里跑，请求线程只负责"转发事件 + 探测断开"。
      为什么要分线程：wsgiref 在客户端断开时只是吞掉 BrokenPipe 然后返回，
      既不关闭响应生成器也不抛进生成器里。只有 yield 出下一段、写 socket
      失败时才可能发现断开——模型沉默半分钟、或工具跑得久的时候，用户
      点了【停止】，后端其实一无所知，照跑不误。现在请求线程最多等 1 秒
      就做一次断开探测（chat/disconnect.py），发现断开就置取消标记并打断
      正在接收的流，run_agent 随即退出。
    - message/done/cancelled 事件落库（只在请求线程写：sqlite 写锁跨线程
      会撞成 table is locked，工作线程只往队列里放事件）。
    - checkpoint 事件把运行游标（轮次 / token / 挂起审批）写进 AgentRun，
      这是断点续跑的持久化层；done/error/cancelled 落运行终态。
    - 收尾兜底：流结束运行还在 running（没送到终态）就标记 interrupted，
      可以手动恢复。

    run_row：复用的运行记录（断点恢复）；None 则新建一条 chat 运行。
    resume：恢复点（checkpoint.ResumePoint）；None = 全新运行。
    prelude：在任何 agent 事件之前先推给前端的通知（如压缩提示）。
    mode：会话的规划模式（auto/plan/off，见 agent_engine/graph/planner.py）。只对
    "全新运行"生效——续跑一律沿用原来的走法：检查点里有计划就接着执行计划，
    没有就是普通循环。续跑时重新判断"要不要拆分"没有意义（活已经干了一半），
    还会让半截的工具调用和一份新计划撞在一起。
    """
    run_started = time.perf_counter()
    if run_row is not None:
        run = run_row
        # 恢复即重新开工：状态翻回 running，旧错误清掉
        run.state = "running"
        run.error = ""
        run.save(update_fields=["state", "error", "updated_at"])
    else:
        run = AgentRun.objects.create(
            run_id=uuid.uuid4().hex, kind="chat", session_id=session_id)

    # 关联 ID 进日志上下文：本次运行的所有日志（含 worker 线程）都自动带上
    update_log_context(session_id=session_id, run_id=run.run_id)
    logger.info("agent run 开始（%s%s）", run.kind,
                "，断点恢复" if run_row is not None else "",
                extra={"event": "run_start", "kind": run.kind,
                       "resumed": run_row is not None})

    def persist(event: dict) -> None:
        """消息落库。只在请求线程里调用：sqlite 的写锁跨线程容易撞成 table is locked。"""
        logger.debug("落库事件 %s", event["type"],
                     extra={"event": "persist", "event_type": event["type"]})
        # "message" 事件是已完成的 OpenAI 格式消息，落库持久化（前端忽略它）
        if event["type"] == "message":
            ChatMessage.objects.create(
                session_id=session_id,
                role=event["message"]["role"],
                payload=event["message"],
            )
        # 最终回答只以 "done" 事件出现，之前没落库，导致刷新后答案消失、
        # 下一轮对话也看不到上一句回答。这里补存一条 assistant 消息。
        elif event["type"] == "done" and event.get("content"):
            payload = {"role": "assistant", "content": event["content"]}
            ChatMessage.objects.create(session_id=session_id, role="assistant", payload=payload)
        # 被取消时已流出一半的回答也存下来，刷新后不至于整句消失
        elif event["type"] == "cancelled" and event.get("content"):
            payload = {"role": "assistant", "content": event["content"]}
            ChatMessage.objects.create(session_id=session_id, role="assistant", payload=payload)

    def track(event: dict) -> None:
        """运行记录的状态机（与 persist 一样只在请求线程里调用）。"""
        kind = event.get("type")
        logger.debug("run 事件 %s", kind,
                     extra={"event": "run_event", "event_type": kind})
        if kind in ("checkpoint", "paused"):
            # 运行游标：恢复时宿主从 run.checkpoint 还原 ResumePoint
            ckpt = {k: v for k, v in event.items() if k != "type"}
            run.checkpoint = ckpt
            run.iteration = int(ckpt.get("iteration") or 0)
            run.usage = ckpt.get("usage") or {}
            if kind == "paused" and ((ckpt.get("plan") or {}).get("phase") == "confirm"):
                # 规划模式：首份计划等用户确认，确认前运行挂起（可从 /chat/runs/plan-confirm 续跑）
                run.state = "awaiting_input"
        elif kind == "plan":
            # 计划快照进检查点：刷新后按它回放计划卡片，中断后凭它续跑
            ckpt = dict(run.checkpoint or {})
            ckpt.setdefault("v", CHECKPOINT_VERSION)
            ckpt.setdefault("iteration", run.iteration)
            ckpt.setdefault("usage", run.usage or {})
            ckpt.setdefault("awaiting", None)
            ckpt["plan"] = event.get("plan")
            run.checkpoint = ckpt
        elif kind == "done":
            run.state = "completed"
        elif kind == "error":
            run.error = str(event.get("message") or "执行出错")
            run.state = "failed"
        elif kind == "cancelled":
            # 用户主动停 / 连接断开：半截回答已落库、历史自洽，可手动续跑
            run.state = "interrupted"
        else:
            return
        run.save(update_fields=["checkpoint", "iteration", "usage",
                                "state", "error", "updated_at"])
        # 终态日志：一次运行一条，回答"这次请求结果如何、耗时多少"
        duration_ms = round((time.perf_counter() - run_started) * 1000, 1)
        if kind == "done":
            logger.info("agent run 完成 (%.1fms)", duration_ms,
                        extra={"event": "run_done", "duration_ms": duration_ms})
        elif kind == "cancelled":
            logger.warning("agent run 被取消 (%.1fms)", duration_ms,
                           extra={"event": "run_cancelled", "duration_ms": duration_ms})
        elif kind == "error":
            logger.error("agent run 失败: %s (%.1fms)", run.error, duration_ms,
                         extra={"event": "run_failed", "duration_ms": duration_ms})

    def event_stream():
        cancel = CancelToken()
        # 工具确认协调器：run_agent 遇到需确认的工具时阻塞在这里等用户决策，
        # 前端凭 approval_required 事件里的 token 调 /chat/approve 唤醒它。
        # 按登记表找到这个流（见模块级 _approval_coordinators 注释）。
        # 断点恢复的运行也走同一机制：挂起的审批重新弹出决策框。
        coordinator = ApprovalCoordinator()
        with _approval_lock:
            _approval_coordinators[session_id] = coordinator
        events = queue.SimpleQueue()
        done = object()  # 哨兵：工作线程结束

        def worker():
            # MCP 连接在工作线程里建、在这里关：它的后台 asyncio 线程由
            # MCPClient 自己管，但从哪个线程建就从哪个线程收尾最稳妥。
            hub = MCPHub(timeout=15.0)
            try:
                if prelude is not None:
                    events.put(prelude)
                if (resume is not None and resume.plan is not None) or (
                        resume is None and mode in ORCHESTRATION_MODES and mode != "off"):
                    # 续跑且检查点里有计划 → 接着执行计划；
                    # 全新运行且没关规划 → 交给编排器（auto 档由它判断要不要拆分）
                    engine = run_planned(history_messages, llm_config, mcp_hub=hub,
                                         cancel=cancel, approvals=coordinator,
                                         skill_mode_resolver=skill_mode_resolver,
                                         resume=resume, mode=mode)
                else:
                    engine = run_agent(history_messages, llm_config, mcp_hub=hub,
                                       cancel=cancel, approvals=coordinator,
                                       skill_mode_resolver=skill_mode_resolver,
                                       resume=resume)
                for event in engine:
                    if event.get("type") == "plan":
                        # 前端确认计划时要指明是哪次运行
                        event["run_id"] = run.run_id
                    events.put(event)
            except Exception:
                # 工作线程里的异常到不了请求线程，不留痕的话请求线程会一直等
                logger.exception("run_agent 执行失败")
                events.put({"type": "error", "message": "执行出错，请查看服务端日志"})
            finally:
                hub.close()
                events.put(done)

        thread = threading.Thread(target=lambda: ctx.run(worker), daemon=True,
                                  name=f"chat-{session_id[:8]}")
        thread.start()
        try:
            while True:
                try:
                    item = events.get(timeout=HEARTBEAT_SECONDS)
                except queue.Empty:
                    if disconnect.client_disconnected(request.environ):
                        return
                    # SSE 注释行：浏览器忽略它；写失败（其他 WSGI 服务器）也会断开
                    yield ": keep-alive\n\n"
                    continue
                if item is done:
                    return
                persist(item)
                track(item)
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
        finally:
            # 客户端断开或关页面：生成器被关闭。置取消标记，并打断正在接收的流
            # （模型沉默时 run_agent 卡在 socket read 上，只置标记得等它自己醒来），
            # 再等工作线程收尾——否则它还会继续跑（花钱）
            cancel.interrupt()
            # 确认等待者也要醒：流都没了，决策无处可去。
            # discard 唤醒后 run_agent 按"未批准"走完收尾（占位结果保持历史自洽）
            coordinator.discard()
            with _approval_lock:
                _approval_coordinators.pop(session_id, None)
            # 等工作线程收尾（它负责关 MCP 连接）。上限 30 秒：正在跑的工具不强杀，
            # 不能让一个卡住的工具把请求线程永远占住
            thread.join(timeout=30.0)
            # 取消后 run_agent 还会补几条事件（没执行的工具的占位结果、半截回答）。
            # 它们是让历史保持自洽的关键：assistant 的 tool_calls 必须每个都有
            # 对应的 tool 结果，否则下一轮请求会被接口拒绝。流已经断了，
            # 所以只落库、不再推送。
            while True:
                try:
                    item = events.get_nowait()
                except queue.Empty:
                    break
                if item is done:
                    break
                persist(item)
                track(item)
            # 兜底：流结束了运行还在 running（终态没送到，比如工作线程被杀），
            # 标记 interrupted 让它可以手动恢复；终态已落的不受影响
            if run.state == "running":
                run.state = "interrupted"
                run.save(update_fields=["state", "updated_at"])
    # 事件流是生成器：函数体要等响应被 WSGI 层消费时才执行，而那时中间件
    # 已经返回。上下文快照必须趁视图执行期（上下文还活着）拍好，worker
    # 线程凭它拿到关联 ID；请求线程的流式日志则直接沿用线程上下文
    ctx = contextvars.copy_context()
    return StreamingHttpResponse(event_stream(), content_type="text/event-stream")


# 本地学习项目用 @csrf_exempt 简化（前端无需处理 token）；
# 生产环境应删除该装饰器，并在前端通过 {% csrf_token %} + X-CSRFToken 头校验。
@csrf_exempt
def chat_stream(request):
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    session_id = str(data.get("session_id", ""))[:64].strip()
    user_text = str(data.get("message", "")).strip()
    if not user_text:
        return JsonResponse({"error": "message 不能为空"}, status=400)
    if not session_id:
        session_id = uuid.uuid4().hex
    # 规划模式可以随消息一起切换（前端下拉框），存回会话，之后的轮次沿用
    orchestration = str(data.get("orchestration", "") or "").strip()
    if orchestration and orchestration not in ORCHESTRATION_MODES:
        return JsonResponse({"error": "orchestration 必须是 auto / plan / off"}, status=400)

    # 会话不存在就建一个（兼容旧前端直接带 session_id 过来的情况），
    # 第一条用户消息自动成为标题
    session, created = ChatSession.objects.get_or_create(session_id=session_id)
    if not session.title:
        session.title = user_text[:80]
    if orchestration:
        session.orchestration = orchestration
    session.save()  # 触发 updated_at，让会话排到左栏最前面

    # 请求元数据：只记长度不记正文（谁=IP+会话、发了多长的消息）；
    # session_id 写进上下文，此后本请求全部日志自动带上
    update_log_context(session_id=session_id)
    logger.info("chat 请求", extra={"event": "chat_request",
                                    "msg_len": len(user_text),
                                    "ip": request.META.get("REMOTE_ADDR", "-")})

    # LLM 配置存后端数据库（页面设置面板保存），空值项由 run_agent 回退 .env
    db_config = LLMConfig.singleton()
    llm_config = {
        "base_url": db_config.base_url,
        "api_key": decrypt_secret(db_config.api_key_encrypted),
        "model": db_config.model,
    }

    # 历史太长就先压缩一次（只在这一轮、只压最老的一段；见 chat/history.py）。
    # 放在加载历史之前：压完的视图才是这一轮真正要发的那份。
    # 压缩是优化不是主路径：这里再兜一层，任何意外都不许把对话挡在后面。
    try:
        compaction = maybe_compact(session_id, llm_config)
    except Exception:
        logger.warning("上下文压缩失败，按未压缩继续", exc_info=True)
        compaction = None

    # 加载要发给模型的历史（最新摘要 + 摘要覆盖点之后的消息），再追加本次用户消息。
    # 注意这跟 /chat/history 返回的不是一回事：那边永远是完整原文。
    history_messages = load_for_model(session_id)

    # ---------- 显式调用（/技能名 [请求]）----------
    # 只认首个 token 恰好命中已知技能的输入；/usr/bin、拼错的命令都按普通消息透传。
    slash = parse_slash_invocation(user_text, get_skill_library())
    model_message = {"role": "user", "content": user_text}
    disabled_notice = None
    if slash is not None:
        skill, rest = slash
        mode = SkillMode.mode_for(skill.slug)
        if mode == "off":
            # 停用的技能：直接回提示，不调 LLM（省钱、响应也确定）。
            # 落库走下面的 persist（done 事件），历史里用户原文 + assistant 提示都在。
            available = "、".join(
                s.name for s in get_skill_library().load_all()
                if SkillMode.mode_for(s.slug) != "off") or "（无）"
            disabled_notice = f"技能「{skill.name}」已停用，无法调用。可用技能：{available}"
        elif mode == "explicit" or mode == "both":
            # 发给模型的消息换成展开版（技能全文 + 本轮请求）；
            # 落库仍存用户原文 /命令，前端刷新后看到的还是原输入。
            model_message = {"role": "user", "content": format_explicit_invocation(skill, rest)}

    user_message = model_message
    history_messages.append(user_message)
    # 落库的是用户原文（user_text），不是发给模型的展开版
    original = {"role": "user", "content": user_text}
    ChatMessage.objects.create(session_id=session_id, role="user", payload=original)

    # 压缩发生了就通知前端（右栏记一条），前端不认识也不会影响对话。
    # 在请求线程里算好：sqlite 的读写在测试环境下只允许请求线程做，线程里再查会撞锁。
    compaction_event = None
    info = compaction_info(compaction)
    if info:
        compaction_event = {'type': 'compaction', **info}

    # 显式调用命中已停用技能：不走 agent 循环，直接回一条 done（同样落库，
    # 历史里用户原文 + assistant 提示都在），省一次 LLM 调用。
    if disabled_notice:
        def disabled_stream():
            ChatMessage.objects.create(
                session_id=session_id, role="assistant",
                payload={"role": "assistant", "content": disabled_notice})
            event = {"type": "done", "content": disabled_notice}
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        return StreamingHttpResponse(disabled_stream(), content_type="text/event-stream")

    return _stream_agent_run(request, session_id=session_id, llm_config=llm_config,
                             history_messages=history_messages,
                             prelude=compaction_event,
                             skill_mode_resolver=SkillMode.mode_for,
                             mode=session.orchestration)


@csrf_exempt
def pending_run(request):
    """GET /chat/runs/pending?session_id=...：会话最近一条可恢复的运行。

    前端据此显示「继续执行」按钮。只有当断点仍是会话里"最新的动静"时
    才返回——用户已经开了新一轮的话，旧断点继续跑会把旧回答插到新
    对话中间，语义就乱了（见 AgentRun.resumable_for 的注释）。
    """
    if request.method != "GET":
        return JsonResponse({"error": "仅支持 GET"}, status=405)
    session_id = str(request.GET.get("session_id", ""))[:64].strip()
    if not session_id:
        return JsonResponse({"error": "session_id 不能为空"}, status=400)
    run = AgentRun.resumable_for(session_id)
    if run is None:
        return JsonResponse({"run": None})
    return JsonResponse({"run": {
        "run_id": run.run_id,
        "state": run.state,
        "iteration": run.iteration,
        # 规划模式：挂着的是一份等确认的计划（按钮文案不同）
        "awaiting_plan": ((run.checkpoint or {}).get("plan") or {}).get("phase") == "confirm",
        "updated_at": run.updated_at.isoformat() if run.updated_at else None,
    }})


# 本地学习项目用 @csrf_exempt 简化（前端无需处理 token）；
# 生产环境应删除该装饰器，并在前端通过 {% csrf_token %} + X-CSRFToken 头校验。
@csrf_exempt
def resume_run(request):
    """POST /chat/runs/resume {"run_id"}：从断点恢复一次被中断的运行。

    手动触发（页面上的「继续执行」按钮）而不是重启后自动拉起：续跑要花
    token，什么时候花由人决定。可恢复的状态：interrupted（中断，含取消
    与进程重启）、awaiting_input（暂停等确认）。

    恢复不追加新消息：历史从 ChatMessage 重建，引擎按落库的检查点接着跑
    ——没结果的工具补跑，已完成的不重复执行。返回 SSE 流，事件格式与
    /chat/stream 完全一致，前端按普通一轮渲染即可。
    """
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)
    run_id = str(data.get("run_id", ""))[:64].strip()
    if not run_id:
        return JsonResponse({"error": "run_id 不能为空"}, status=400)
    run, error = _resumable_run(run_id)
    if error is not None:
        return error
    run_session = ChatSession.objects.filter(session_id=run.session_id).first()
    return _resume_response(request, run, llm_config=_llm_config(), resume=resume_point_of(run),
                            mode=run_session.orchestration if run_session else "auto")


# 本地学习项目用 @csrf_exempt 简化（前端无需处理 token）；
# 生产环境应删除该装饰器，并在前端通过 {% csrf_token %} + X-CSRFToken 头校验。
@csrf_exempt
def plan_confirm(request):
    """POST /chat/runs/plan-confirm {"run_id", "approved", "steps"?}：对一份待确认的计划表态。

    - approved=true：按确认后的计划接着执行。steps 可选——用户在卡片上改过的步骤
      （增删改标题/说明/依赖）；没传就用原计划。改过的步骤要重新过一遍校验
      （id 唯一、依赖成环、不超过上限），不合法直接 400，不替用户猜。
    - approved=false：不按计划走，退回普通循环回答这一条。

    返回 SSE 流，事件格式与 /chat/stream 一致。只有"等确认"状态下的运行能调；
    调用后运行不再可确认（防重复提交）。
    """
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)
    run_id = str(data.get("run_id", ""))[:64].strip()
    if not run_id:
        return JsonResponse({"error": "run_id 不能为空"}, status=400)
    run, error = _resumable_run(run_id)
    if error is not None:
        return error
    ckpt = dict(run.checkpoint or {})
    plan = ckpt.get("plan") or {}
    ckpt.setdefault("v", CHECKPOINT_VERSION)
    ckpt.setdefault("iteration", run.iteration or 1)
    ckpt.setdefault("usage", run.usage or {})
    if plan.get("phase") != "confirm":
        return JsonResponse({"error": "该运行没有待确认的计划"}, status=409)

    if data.get("approved") is True:
        if data.get("steps") is not None:
            steps = _normalize_steps(data.get("steps"), strict=True)
            if steps is None:
                return JsonResponse({"error": "计划不合法：每步需要有 id 和标题，依赖只能指向"
                                              "排在前面的步骤（不能成环），且不超过步数上限"},
                                     status=400)
            plan["steps"] = steps
        plan["phase"] = "execute"
    else:
        plan["phase"] = "direct"
    ckpt["plan"] = plan
    run.checkpoint = ckpt
    run.save(update_fields=["checkpoint", "updated_at"])
    logger.info("计划确认: %s", "执行" if plan["phase"] == "execute" else "退回普通循环",
                extra={"event": "plan_confirmed", "approved": plan["phase"] == "execute",
                       "steps": len(plan.get("steps") or [])})
    run_session = ChatSession.objects.filter(session_id=run.session_id).first()
    return _resume_response(request, run, llm_config=_llm_config(),
                            resume=ResumePoint.from_dict(run.checkpoint),
                            mode=run_session.orchestration if run_session else "auto")


@csrf_exempt
def orchestration_save(request):
    """POST /chat/orchestration {"session_id", "mode": "auto"|"plan"|"off"}：设置会话的规划模式。"""
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = _json_body(request)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)
    session_id = str(data.get("session_id", "")).strip()
    mode = str(data.get("mode", "")).strip()
    if not session_id:
        return JsonResponse({"error": "缺少 session_id"}, status=400)
    if mode not in ORCHESTRATION_MODES:
        return JsonResponse({"error": "mode 必须是 auto / plan / off"}, status=400)
    updated = ChatSession.objects.filter(session_id=session_id).update(orchestration=mode)
    if not updated:
        return JsonResponse({"error": "会话不存在"}, status=404)
    return JsonResponse({"ok": True, "mode": mode})


def _llm_config() -> dict:
    db_config = LLMConfig.singleton()
    return {
        "base_url": db_config.base_url,
        "api_key": decrypt_secret(db_config.api_key_encrypted),
        "model": db_config.model,
    }


def resume_point_of(run: AgentRun) -> "ResumePoint | None":
    """检查点损坏/缺失时 from_dict 返回 None：按全新运行处理（整轮重跑）。"""
    return ResumePoint.from_dict(run.checkpoint)


def _resumable_run(run_id: str):
    """取出一条可恢复的 chat 运行；不可恢复时第二个返回值是现成的错误响应。"""
    run = AgentRun.objects.filter(run_id=run_id).first()
    if run is None:
        return None, JsonResponse({"error": "运行不存在"}, status=404)
    if run.kind != "chat":
        return None, JsonResponse(
            {"error": "A2A 任务请带 taskId 发消息恢复，不走这个端点"}, status=400)
    if run.state not in AgentRun.RESUMABLE_STATES:
        return None, JsonResponse({"error": f"运行状态为 {run.state}，不可恢复"}, status=409)
    latest = AgentRun.resumable_for(run.session_id)
    if latest is None or latest.run_id != run.run_id:
        return None, JsonResponse(
            {"error": "该断点已不是会话里最新的动静，不能恢复"}, status=409)
    return run, None


def _resume_response(request, run, *, llm_config: dict, resume, mode: str):
    # 历史照 chat_stream 的口径重建（摘要 + 覆盖点之后），但不再追加新
    # 用户消息、也不再触发压缩——压缩是发起那一轮之前做的事，恢复只用结果。
    history_messages = load_for_model(run.session_id)
    return _stream_agent_run(request, session_id=run.session_id, llm_config=llm_config,
                             history_messages=history_messages,
                             run_row=run, resume=resume,
                             skill_mode_resolver=SkillMode.mode_for, mode=mode)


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


# ---------------------------------------------------------------------------
# 外部 MCP 服务管理
# ---------------------------------------------------------------------------

def _spec_to_dict(spec: MCPServerSpec, source: str) -> dict:
    return {
        "name": spec.name,
        "transport": spec.transport,
        "command": spec.command,
        "args": spec.args,
        "cwd": spec.cwd or "",
        "url": spec.url,
        "enabled": spec.enabled,
        "source": source,
        # env/headers 可能含密钥，只说明有几个键，不回传值
        "env_keys": sorted(spec.env.keys()),
        "header_keys": sorted(spec.headers.keys()),
    }


def _cwd_problem(spec: MCPServerSpec) -> str:
    """stdio 服务的 cwd 必须是真实存在的目录；返回错误说明，没问题返回空串。

    空的 cwd 是合法的（继承当前进程的工作目录），不在这里拦。
    """
    if spec.transport != "stdio" or not spec.cwd:
        return ""
    if not Path(spec.cwd).is_dir():
        return (f"工作目录不存在：{spec.cwd}。"
                "仓库改名或搬家后，旧配置里的绝对路径会失效，"
                "请改成当前项目根目录（内置服务可点「更新配置」自动修正）。")
    return ""


def mcp_list(request):
    """列出所有服务：数据库的在前（可编辑），文件的在后（只读）。"""
    db_specs = []
    for row in MCPServerConfig.objects.all():
        db_specs.append(_spec_to_dict(MCPServerSpec.from_dict({
            "name": row.name, "transport": row.transport, "command": row.command,
            "args": row.args, "env": row.env, "cwd": row.cwd, "url": row.url,
            "headers": row.headers, "enabled": row.enabled,
        }), "database"))
    file_specs = [_spec_to_dict(s, "file") for s in load_file_specs()]
    return JsonResponse({"servers": db_specs + file_specs})


# 本地学习项目用 @csrf_exempt 简化；生产环境应改为 token 校验。
@csrf_exempt
def mcp_save(request):
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    spec = MCPServerSpec.from_dict(data)
    error = spec.validate()
    if error:
        return JsonResponse({"error": error}, status=400)

    # 工作目录不存在时立刻拦下，而不是存进去等下次连接才炸：
    # 子进程用这个 cwd 启动会直接 FileNotFoundError，而报错要到点「测试」时才出现，
    # 中间那段时间界面看起来一切正常。仓库改过名（agent_ybh -> glassbox）导致
    # 存量配置全部指向旧目录，就是这么发生的。
    cwd_error = _cwd_problem(spec)
    if cwd_error:
        return JsonResponse({"error": cwd_error}, status=400)

    existing = MCPServerConfig.objects.filter(name=spec.name).first()
    # 面板回显不回传 env/headers 值（可能含密钥）；表单留空表示"保持原样"，不是清空
    env = data.get("env") if "env" in data else (existing.env if existing else {})
    headers = data.get("headers") if "headers" in data else (existing.headers if existing else {})
    # 同理：编辑已停用的服务不应悄悄把它重新启用
    enabled = data.get("enabled", existing.enabled if existing else True)

    row, created = MCPServerConfig.objects.update_or_create(
        name=spec.name,
        defaults={
            "transport": spec.transport,
            "command": spec.command,
            "args": spec.args,
            "env": env if isinstance(env, dict) else {},
            "headers": headers if isinstance(headers, dict) else {},
            "cwd": spec.cwd or "",
            "url": spec.url,
            "enabled": bool(enabled),
        },
    )
    # 只记 name/transport：env/headers 的值可能含密钥，与 _spec_to_dict 的
    # "只回显键名" 口径一致。注意 extra 不能用 "name"/"created"（LogRecord 保留属性）
    logger.info("MCP 服务配置已%s", "创建" if created else "更新",
                extra={"event": "mcp_config_saved", "server_name": row.name,
                       "transport": spec.transport})
    return JsonResponse({"ok": True, "created": created, "name": row.name})


@csrf_exempt
def mcp_delete(request):
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    name = str(data.get("name", "")).strip()
    deleted, _ = MCPServerConfig.objects.filter(name=name).delete()
    if not deleted:
        # 明确区分：可能它只存在于 mcp.json（文件里的本页面删不掉）
        return JsonResponse({"error": f"数据库里没有服务 {name}（mcp.json 里的服务请直接改文件）"}, status=404)
    logger.info("MCP 服务配置已删除",
                extra={"event": "mcp_config_deleted", "server_name": name})
    return JsonResponse({"ok": True})


@csrf_exempt
def mcp_test(request):
    """试连一个服务并列出工具，用于设置面板的"测试连接"。"""
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    spec = MCPServerSpec.from_dict(data)
    error = spec.validate()
    if error:
        return JsonResponse({"ok": False, "error": error}, status=400)

    client = MCPClient(spec, timeout=15.0)
    try:
        remote = client.connect()
        return JsonResponse({
            "ok": True,
            "tools": [
                {"name": t["function"]["name"], "description": t["function"]["description"]}
                for t in remote
            ],
        })
    except Exception as e:
        return JsonResponse({"ok": False, "error": f"{type(e).__name__}: {e}"})
    finally:
        client.close()


# ---------------------------------------------------------------------------
# MCP 管理页专用接口
# ---------------------------------------------------------------------------

def mcp_builtin(request):
    """内置本地 MCP 目录（文件系统 / SQLite），并标注是否已经添加过。

    除了 installed，还给出 stale：数据库里存的 cwd/env 与内置定义现算出来的
    值不一致。仓库改名或搬家后，存量配置会全部变成 stale——服务连不上，
    但界面上只显示一条 FileNotFoundError，看不出是"该重新同步了"。
    """
    rows = {r.name: r for r in MCPServerConfig.objects.all()}
    installed = set(rows) | {s.name for s in load_file_specs()}
    items = []
    for spec in builtin_specs():
        spec["installed"] = spec["name"] in installed
        row = rows.get(spec["name"])
        # 没安装过就谈不上 stale（按钮本来就是"添加"）
        spec["stale"] = bool(row) and (
            (row.cwd or "") != spec["cwd"]
            or (row.env or {}) != spec["env"]
            or list(row.args or []) != list(spec["args"])
        )
        items.append(spec)
    return JsonResponse({"builtins": items})


@csrf_exempt
def mcp_confirm_tools(request):
    """用户确认一个服务当前的工具清单（rug pull 防护的确认动作）。

    POST /chat/mcp/confirm  {"name": "...", "digest": "..."}
    服务端会用数据库里存的配置现场重连一次、重算清单指纹，必须与请求里的
    digest 一致才接受——确认的是"用户刚看到的那份清单"。如果用户看完
    检测结果清单又变了（服务端行为就是这样的），这个请求会被拒绝，
    让他重新看一遍再确认。只对数据库来源生效；mcp.json 的服务没有存储位。
    """
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = _json_body(request)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    name = str(data.get("name", "")).strip()
    digest = str(data.get("digest", "")).strip()
    if not name or not digest:
        return JsonResponse({"error": "缺少 name 或 digest"}, status=400)

    row = MCPServerConfig.objects.filter(name=name).first()
    if row is None:
        return JsonResponse({"error": "服务不存在（mcp.json 来源的服务不支持确认）"}, status=404)

    # 现场重连重算：确认动作不能信客户端报上来的清单
    spec = next((s for s in load_specs() if s.name == name), None)
    if spec is None:
        return JsonResponse({"error": "服务不存在或已停用"}, status=404)
    client = MCPClient(spec, timeout=15.0)
    try:
        remote = client.connect()
        current = tool_digest(remote)
    except Exception as e:
        return JsonResponse({"ok": False, "error": f"连接失败，无法确认：{e}"}, status=502)
    finally:
        client.close()

    if current != digest:
        return JsonResponse({
            "ok": False,
            "error": "清单与检测时不一致（服务端又变了），请重新检测后再确认",
        }, status=409)

    row.tool_digest = current
    row.tool_confirmed_at = timezone.now()
    row.save(update_fields=["tool_digest", "tool_confirmed_at"])
    return JsonResponse({"ok": True, "digest_state": "confirmed",
                         "tool_digest": current,
                         "tool_confirmed_at": row.tool_confirmed_at.isoformat()})


@csrf_exempt
def mcp_toggle(request):
    """启用 / 停用一个数据库里的服务；mcp.json 的只读，不能从页面停用。"""
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    name = str(data.get("name", "")).strip()
    enabled = bool(data.get("enabled", True))
    row = MCPServerConfig.objects.filter(name=name).first()
    if row is None:
        return JsonResponse({"error": f"数据库里没有服务 {name}（mcp.json 里的服务请直接改文件）"}, status=404)

    row.enabled = enabled
    row.save(update_fields=["enabled"])
    return JsonResponse({"ok": True, "name": name, "enabled": enabled})


@csrf_exempt
def mcp_test_stored(request):
    """按名字测试一个已保存的服务（会带上数据库里的 env，不回传 env 本身）。"""
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    name = str(data.get("name", "")).strip()
    spec = next((s for s in load_specs() if s.name == name), None)
    if spec is None:
        return JsonResponse({"ok": False, "error": "服务不存在或已停用"}, status=404)

    client = MCPClient(spec, timeout=15.0)
    try:
        remote = client.connect()
        payload = {
            "ok": True,
            "tools": [
                {
                    "name": t["_mcp"]["tool"],
                    "description": t["function"]["description"],
                    "parameters": t["function"]["parameters"],
                }
                for t in remote
            ],
        }
        payload.update(_tool_digest_payload(spec.name, remote))
        return JsonResponse(payload)
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)})
    finally:
        client.close()


def _digest_state(row, digest: str) -> str:
    """比对指纹，返回三态：confirmed（未变）/ changed（变了）/ new（从未确认）。"""
    if row is None or not row.tool_digest:
        return "new"
    return "confirmed" if row.tool_digest == digest else "changed"


def _tool_digest_payload(name: str, tools: list[dict]) -> dict:
    """给 mcp_status / mcp_test_stored 共用的指纹字段。"""
    digest = tool_digest(tools)
    row = MCPServerConfig.objects.filter(name=name).first()
    return {"tool_digest": digest, "digest_state": _digest_state(row, digest),
            "tool_confirmed_at": row.tool_confirmed_at.isoformat() if (row and row.tool_confirmed_at) else None}


def mcp_status(request):
    """逐个连接已启用的服务，返回状态、耗时与工具清单（管理页初次加载用）。

    串行连接：本地 2–3 个服务，每个约 1–2 秒；并发化会引入线程池与调试成本，
    暂时不值得。单个服务失败只记录，不影响其他服务。
    """
    import time

    db_names = set(MCPServerConfig.objects.values_list("name", flat=True))
    file_names = {s.name for s in load_file_specs()}

    servers = []
    for spec in load_specs():
        started = time.perf_counter()
        client = MCPClient(spec, timeout=15.0)
        item = {
            "name": spec.name,
            "transport": spec.transport,
            "command": spec.command,
            "args": spec.args,
            "url": spec.url,
            "cwd": spec.cwd or "",
            "source": "database" if spec.name in db_names else "file" if spec.name in file_names else "builtin",
            "enabled": True,
            "ok": False,
            "tools": [],
            "error": "",
        }
        try:
            tools = client.connect()
            item["ok"] = True
            item["tools"] = [
                {
                    "name": t["_mcp"]["tool"],
                    "description": t["function"]["description"],
                    "parameters": t["function"]["parameters"],
                }
                for t in tools
            ]
            # rug pull 检测：与用户上次确认的清单指纹比对
            item.update(_tool_digest_payload(spec.name, tools))
        except Exception as e:
            item["error"] = str(e)
        finally:
            client.close()
            item["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        servers.append(item)

    return JsonResponse({"servers": servers})
