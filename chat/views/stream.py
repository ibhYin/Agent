"""聊天主流程：跑一次 agent 运行并以 SSE 转发；工具确认协调器的登记表也在这里。

迁移自 Django StreamingHttpResponse 版本，行为逐条对应：
- run_agent 仍在工作线程里跑（ctx.run 携带日志上下文），请求线程只转发事件；
  sqlite 只在转发线程写（跨线程写锁会撞 table is locked）
- 客户端断开：Django 时代靠 runserver 的 socket 猴补丁探测；ASGI 下框架
  会取消响应任务，_sse_body 包裹层借此显式 close 底层生成器（starlette
  自己的包裹层不 close，见 _sse_body 注释），finally 收尾链（取消/摘登记
  表/等线程/排干落库）随即执行，语义不变且不再依赖特定服务器
"""
import contextvars
import json
import logging
import queue
import threading
import time
import uuid

from fastapi import APIRouter, Body, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select, update

from agent_engine.approvals import ApprovalCoordinator
from agent_engine.graph.checkpoint import CHECKPOINT_VERSION
from agent_engine.graph.planner import MODES as ORCHESTRATION_MODES, run_planned
from agent_engine.graph.react import CancelToken, get_skill_library, run_agent
from agent_engine.mcp.config import MCPHub
from agent_engine.tools.skills import format_explicit_invocation, parse_slash_invocation
from glassbox.logging_kit import update_log_context

from ..crypto import decrypt_secret
from ..db import session_scope, utcnow
from ..history import compaction_info, load_for_model, maybe_compact
from ..models import AgentRun, ChatMessage, ChatSession, LLMConfig, SkillMode
from .responses import json_response

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chat")

# SSE 心跳间隔：转发线程最多这么久就发一条心跳
HEARTBEAT_SECONDS = 1.0


class _StopIteration(Exception):
    pass


def _next_or_stop(iterator):
    """next() 的线程安全版本：StopIteration 不能穿线程池，换成自定异常。"""
    try:
        return next(iterator)
    except StopIteration:
        raise _StopIteration


async def _sse_body(sync_gen):
    """把同步 SSE 生成器包成 async 体，收尾时显式 close 底层生成器。

    starlette 自带的 iterate_in_threadpool 在流被取消（客户端断开）时
    不会 close 底层同步生成器——event_stream 的 finally 收尾链（置取消、
    摘登记表、等线程、排干落库）就永远不会执行。这里自己包一层：
    正常结束、任务取消、写失败（OSError）任何退出路径都走 finally，
    并用 shield 保证 close 在取消期间也能跑完。
    """
    import anyio

    it = iter(sync_gen)
    try:
        while True:
            try:
                yield await anyio.to_thread.run_sync(_next_or_stop, it)
            except _StopIteration:
                break
    finally:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(lambda: getattr(it, "close", lambda: None)())


# 工具确认协调器登记表：session_id -> ApprovalCoordinator。
# approve 请求与 chat_stream 是两条独立的 HTTP 连接，靠这张表找到
# "正在等确认的那个流"。聊天流结束时必须摘掉自己（见 event_stream 的 finally）。
_approval_coordinators: dict[str, "ApprovalCoordinator"] = {}


_approval_lock = threading.Lock()


def _stream_agent_run(*, session_id: str, llm_config: dict,
                      history_messages: list, run_row=None, resume=None,
                      prelude: dict | None = None, skill_mode_resolver=None,
                      mode: str = "auto", mcp_specs: list | None = None):
    """跑一次 run_agent 并以 SSE 转发——chat_stream 与断点恢复共用这套机制。

    chat_stream 只负责"准备一次新对话"（会话/配置/历史/斜杠命令），运行
    机制本身都在这里，两边行为完全一致：

    - run_agent 放到工作线程里跑，转发线程只负责"转发事件 + 心跳"。
      断开由 ASGI 框架感知：客户端断开会关闭生成器，finally 里的收尾链
      置取消标记并打断正在接收的流，run_agent 随即退出。
    - message/done/cancelled 事件落库（只在转发线程写：sqlite 写锁跨线程
      会撞成 table is locked，工作线程只往队列里放事件）。
    - checkpoint 事件把运行游标（轮次 / token / 挂起审批）写进 AgentRun，
      这是断点续跑的持久化层；done/error/cancelled 落运行终态。
    - 收尾兜底：流结束运行还在 running（没送到终态）就标记 interrupted，
      可以手动恢复。

    run_row：复用的运行记录（断点恢复，detach 实例，只读其标识字段）；
    None 则新建一条 chat 运行。
    resume：恢复点（checkpoint.ResumePoint）；None = 全新运行。
    prelude：在任何 agent 事件之前先推给前端的通知（如压缩提示）。
    mode：会话的规划模式（auto/plan/off，见 agent_engine/graph/planner.py）。只对
    "全新运行"生效——续跑一律沿用原来的走法：检查点里有计划就接着执行计划，
    没有就是普通循环。续跑时重新判断"要不要拆分"没有意义（活已经干了一半），
    还会让半截的工具调用和一份新计划撞在一起。
    """
    run_started = time.perf_counter()
    # 运行记录的内存视图：track 状态机改这里，save_run 落库。
    # 用 dict 而不是散变量：嵌套函数改键值即可，不碰 Python 的作用域重绑规则
    run = {
        "state": "running", "error": "",
        "iteration": 0, "usage": {}, "checkpoint": {},
    }
    if run_row is not None:
        run_db_id = run_row.id
        run_kind = run_row.kind
        run_key = run_row.run_id
        run["iteration"] = int(run_row.iteration or 0)
        run["usage"] = dict(run_row.usage or {})
        run["checkpoint"] = dict(run_row.checkpoint or {})
        # 恢复即重新开工：状态翻回 running，旧错误清掉
        with session_scope() as s:
            s.execute(update(AgentRun).where(AgentRun.id == run_db_id)
                      .values(state="running", error="", updated_at=utcnow()))
    else:
        run_db_id = None
        run_kind = "chat"
        run_key = uuid.uuid4().hex
        with session_scope() as s:
            row = AgentRun(run_id=run_key, kind=run_kind, session_id=session_id)
            s.add(row)
            s.flush()
            run_db_id = row.id

    run_resumed = run_row is not None

    # 关联 ID 进日志上下文：本次运行的所有日志（含 worker 线程）都自动带上
    update_log_context(session_id=session_id, run_id=run_key)
    logger.info("agent run 开始（%s%s）", run_kind,
                "，断点恢复" if run_resumed else "",
                extra={"event": "run_start", "kind": run_kind,
                       "resumed": run_resumed})

    def persist(event: dict) -> None:
        """消息落库。只在转发线程里调用：sqlite 的写锁跨线程容易撞成 table is locked。"""
        logger.debug("落库事件 %s", event["type"],
                     extra={"event": "persist", "event_type": event["type"]})
        rows = []
        # "message" 事件是已完成的 OpenAI 格式消息，落库持久化（前端忽略它）
        if event["type"] == "message":
            rows.append((event["message"]["role"], event["message"]))
        # 最终回答只以 "done" 事件出现，之前没落库，导致刷新后答案消失、
        # 下一轮对话也看不到上一句回答。这里补存一条 assistant 消息。
        elif event["type"] == "done" and event.get("content"):
            rows.append(("assistant", {"role": "assistant", "content": event["content"]}))
        # 被取消时已流出一半的回答也存下来，刷新后不至于整句消失
        elif event["type"] == "cancelled" and event.get("content"):
            rows.append(("assistant", {"role": "assistant", "content": event["content"]}))
        if rows:
            with session_scope() as s:
                for role, payload in rows:
                    s.add(ChatMessage(session_id=session_id, role=role, payload=payload))

    def save_run() -> None:
        """运行记录落库（对应旧 run.save(update_fields=[...])）。"""
        with session_scope() as s:
            s.execute(update(AgentRun).where(AgentRun.id == run_db_id).values(
                checkpoint=run["checkpoint"], iteration=run["iteration"],
                usage=run["usage"], state=run["state"], error=run["error"],
                updated_at=utcnow()))

    def track(event: dict) -> None:
        """运行记录的状态机（与 persist 一样只在转发线程里调用）。"""
        kind = event.get("type")
        logger.debug("run 事件 %s", kind,
                     extra={"event": "run_event", "event_type": kind})
        if kind in ("checkpoint", "paused"):
            # 运行游标：恢复时宿主从 run.checkpoint 还原 ResumePoint
            ckpt = {k: v for k, v in event.items() if k != "type"}
            run["checkpoint"] = ckpt
            run["iteration"] = int(ckpt.get("iteration") or 0)
            run["usage"] = ckpt.get("usage") or {}
            if kind == "paused" and ((ckpt.get("plan") or {}).get("phase") == "confirm"):
                # 规划模式：首份计划等用户确认，确认前运行挂起（可从 /chat/runs/plan-confirm 续跑）
                run["state"] = "awaiting_input"
        elif kind == "plan":
            # 计划快照进检查点：刷新后按它回放计划卡片，中断后凭它续跑
            ckpt = dict(run["checkpoint"] or {})
            ckpt.setdefault("v", CHECKPOINT_VERSION)
            ckpt.setdefault("iteration", run["iteration"])
            ckpt.setdefault("usage", run["usage"] or {})
            ckpt.setdefault("awaiting", None)
            ckpt["plan"] = event.get("plan")
            run["checkpoint"] = ckpt
        elif kind == "done":
            run["state"] = "completed"
        elif kind == "error":
            run["error"] = str(event.get("message") or "执行出错")
            run["state"] = "failed"
        elif kind == "cancelled":
            # 用户主动停 / 连接断开：半截回答已落库、历史自洽，可手动续跑
            run["state"] = "interrupted"
        else:
            return
        save_run()
        # 终态日志：一次运行一条，回答"这次请求结果如何、耗时多少"
        duration_ms = round((time.perf_counter() - run_started) * 1000, 1)
        if kind == "done":
            logger.info("agent run 完成 (%.1fms)", duration_ms,
                        extra={"event": "run_done", "duration_ms": duration_ms})
        elif kind == "cancelled":
            logger.warning("agent run 被取消 (%.1fms)", duration_ms,
                           extra={"event": "run_cancelled", "duration_ms": duration_ms})
        elif kind == "error":
            logger.error("agent run 失败: %s (%.1fms)", run["error"], duration_ms,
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
            # specs 必须是请求线程读好传进来的（读库不能在工作线程做，
            # sqlite 撞上别的线程的写事务就是 table is locked）
            hub = MCPHub(specs=mcp_specs if mcp_specs is not None else load_specs_safe(),
                         timeout=15.0)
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
                        event["run_id"] = run_key
                    events.put(event)
            except Exception:
                # 工作线程里的异常到不了转发线程，不留痕的话转发线程会一直等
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
                    # SSE 注释行：浏览器忽略它；框架在客户端断开时会取消整个
                    # 响应任务并关闭本生成器（finally 收尾）
                    yield ": keep-alive\n\n"
                    continue
                if item is done:
                    return
                persist(item)
                track(item)
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
        finally:
            # 客户端断开或关页面：生成器被关闭（ASGI 框架取消响应任务）。
            # 置取消标记，并打断正在接收的流（模型沉默时 run_agent 卡在
            # socket read 上，只置标记得等它自己醒来），再等工作线程收尾——
            # 否则它还会继续跑（花钱）
            cancel.interrupt()
            # 确认等待者也要醒：流都没了，决策无处可去。
            # discard 唤醒后 run_agent 按"未批准"走完收尾（占位结果保持历史自洽）
            coordinator.discard()
            with _approval_lock:
                _approval_coordinators.pop(session_id, None)
            # 等工作线程收尾（它负责关 MCP 连接）。上限 30 秒：正在跑的工具不强杀，
            # 不能让一个卡住的工具把转发线程永远占住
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
            if run["state"] == "running":
                run["state"] = "interrupted"
                save_run()

    # 生成器函数体要等响应被框架消费时才执行，而那时中间件/端点已经返回。
    # 上下文快照必须趁端点执行期（上下文还活着）拍好，worker 线程凭它拿到
    # 关联 ID；转发线程的流式日志则直接沿用线程上下文
    ctx = contextvars.copy_context()
    return StreamingResponse(_sse_body(event_stream()), media_type="text/event-stream")


def load_specs_safe():
    """端点执行期读出 MCP specs（含数据库配置），交给工作线程用。

    读库必须发生在请求线程：worker 线程里再读，sqlite 撞上别的线程的
    写事务就是 "table is locked"（与 a2a_views._mcp_specs 同一纪律）。
    """
    from agent_engine.mcp.config import load_specs
    from ..models import load_db_specs
    try:
        return load_specs(db_specs=load_db_specs())
    except Exception:
        logger.warning("读取 MCP 配置失败，本次对话不带 MCP 工具", exc_info=True)
        return []


@router.post("/stream")
async def chat_stream(request: Request, data: dict = Body(default={})):
    session_id = str(data.get("session_id", ""))[:64].strip()
    user_text = str(data.get("message", "")).strip()
    if not user_text:
        return json_response({"error": "message 不能为空"}, status_code=400)
    if not session_id:
        session_id = uuid.uuid4().hex
    # 规划模式可以随消息一起切换（前端下拉框），存回会话，之后的轮次沿用
    orchestration = str(data.get("orchestration", "") or "").strip()
    if orchestration and orchestration not in ORCHESTRATION_MODES:
        return json_response({"error": "orchestration 必须是 auto / plan / off"}, status_code=400)

    # 会话不存在就建一个（兼容旧前端直接带 session_id 过来的情况），
    # 第一条用户消息自动成为标题；保存触发 updated_at，让会话排到左栏最前面
    with session_scope() as s:
        session = s.scalars(
            select(ChatSession).where(ChatSession.session_id == session_id)).first()
        if session is None:
            session = ChatSession(session_id=session_id)
            s.add(session)
        if not session.title:
            session.title = user_text[:80]
        if orchestration:
            session.orchestration = orchestration
        session.updated_at = utcnow()
        s.flush()

    # 请求元数据：只记长度不记正文（谁=IP+会话、发了多长的消息）；
    # session_id 写进上下文，此后本请求全部日志自动带上
    client = request.client
    ip = client.host if client else "-"
    update_log_context(session_id=session_id)
    logger.info("chat 请求", extra={"event": "chat_request",
                                    "msg_len": len(user_text),
                                    "ip": ip})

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
        skill_mode = SkillMode.mode_for(skill.slug)
        if skill_mode == "off":
            # 停用的技能：直接回提示，不调 LLM（省钱、响应也确定）。
            # 落库走下面的 persist（done 事件），历史里用户原文 + assistant 提示都在。
            available = "、".join(
                s.name for s in get_skill_library().load_all()
                if SkillMode.mode_for(s.slug) != "off") or "（无）"
            disabled_notice = f"技能「{skill.name}」已停用，无法调用。可用技能：{available}"
        elif skill_mode == "explicit" or skill_mode == "both":
            # 发给模型的消息换成展开版（技能全文 + 本轮请求）；
            # 落库仍存用户原文 /命令，前端刷新后看到的还是原输入。
            model_message = {"role": "user", "content": format_explicit_invocation(skill, rest)}

    user_message = model_message
    history_messages.append(user_message)
    # 落库的是用户原文（user_text），不是发给模型的展开版
    with session_scope() as s:
        s.add(ChatMessage(session_id=session_id, role="user",
                          payload={"role": "user", "content": user_text}))

    # 压缩发生了就通知前端（右栏记一条），前端不认识也不会影响对话。
    # 在请求线程里算好：sqlite 的读写在请求线程做，线程里再查会撞锁。
    compaction_event = None
    info = compaction_info(compaction)
    if info:
        compaction_event = {'type': 'compaction', **info}

    # 显式调用命中已停用技能：不走 agent 循环，直接回一条 done（同样落库，
    # 历史里用户原文 + assistant 提示都在），省一次 LLM 调用。
    if disabled_notice:
        def disabled_stream():
            with session_scope() as s:
                s.add(ChatMessage(
                    session_id=session_id, role="assistant",
                    payload={"role": "assistant", "content": disabled_notice}))
            event = {"type": "done", "content": disabled_notice}
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        return StreamingResponse(disabled_stream(), media_type="text/event-stream")

    return _stream_agent_run(session_id=session_id, llm_config=llm_config,
                             history_messages=history_messages,
                             prelude=compaction_event,
                             skill_mode_resolver=SkillMode.mode_for,
                             mode=session.orchestration,
                             mcp_specs=load_specs_safe())
