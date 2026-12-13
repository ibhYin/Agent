"""聊天主流程：跑一次 agent 运行并以 SSE 转发；工具确认协调器的登记表也在这里。"""

import contextvars
import json
import logging
import queue
import threading
import time
import uuid
from django.http import JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import csrf_exempt
from agent_engine.graph.react import CancelToken, get_skill_library, run_agent
from agent_engine.approvals import ApprovalCoordinator
from agent_engine.graph.checkpoint import CHECKPOINT_VERSION
from agent_engine.mcp.config import MCPHub
from agent_engine.graph.planner import MODES as ORCHESTRATION_MODES, run_planned
from agent_engine.tools.skills import format_explicit_invocation, parse_slash_invocation
from .. import disconnect
from ..crypto import decrypt_secret
from ..history import compaction_info, load_for_model, maybe_compact
from ..models import AgentRun, ChatMessage, ChatSession, LLMConfig, SkillMode
from glassbox.logging_kit import update_log_context

logger = logging.getLogger(__name__)

# SSE 心跳间隔：请求线程最多这么久就做一次断开探测，并发一条心跳
HEARTBEAT_SECONDS = 1.0


# 工具确认协调器登记表：session_id -> ApprovalCoordinator。
# approve 请求与 chat_stream 是两条独立的 HTTP 连接，靠这张表找到
# "正在等确认的那个流"。聊天流结束时必须摘掉自己（见 event_stream 的 finally）。
_approval_coordinators: dict[str, "ApprovalCoordinator"] = {}


_approval_lock = threading.Lock()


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
