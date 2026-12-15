"""A2A（Agent2Agent）服务端接入：让别的 agent 能把本项目当 agent 调用。

和 MCP 的区别（这是本文件存在的理由）：
- MCP：对外提供**工具**，调用是离散、无状态的
- A2A：对外提供**agent**，任务是长生命周期的，可多轮、可取消、有产物

端点：
- GET  /agent-card.json     AgentCard，供发现（规范建议放在 .well-known 下）
- GET  /a2a/guide           连接说明：方法、信封、SSE 形态、版本头（机器可读）
- POST /a2a                 JSON-RPC 2.0 端点（v1.0 方法名：SendMessage 等）
- GET  /a2a                 返回 405，提示用 POST

会话复用：A2A 的 contextId 直接映射到本项目的 ChatSession，
所以外部 agent 的对话会出现在左栏，能在页面上接着聊。

协议版本：**v1.0**。与 0.2.5 的差异见 agent_engine/a2a/protocol.py 顶部说明。

线程纪律（对应 Django 时代的多线程 dev server）：
- SendMessage 的阻塞等待（runner.wait 最长 180 秒）在端点的同步执行里，
  starlette 把它放线程池跑，不占事件循环
- sqlite 读库必须在请求线程；后台线程只写，且写穿回调带 locked 重试
- 短会话即开即关（NullPool），不再需要手动关 Django 的线程局部连接
"""
import json
import logging
import time

import agent_engine.a2a.protocol as proto
from agent_engine.a2a.server import TaskRunner, TaskStore  # noqa: E402  进程内共享
from agent_engine.mcp.config import MCPHub
from datetime import timezone as _tz
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from glassbox.logging_kit import update_log_context
from sqlalchemy import select, update as sa_update
from sqlalchemy.exc import OperationalError
from starlette.concurrency import run_in_threadpool

from .crypto import decrypt_secret
from .db import session_scope, utcnow
from .history import load_for_model, maybe_compact
from .models import AgentRun, ChatMessage, ChatSession, LLMConfig, load_db_specs
from .views.responses import json_response
from .views.stream import _sse_body

logger = logging.getLogger(__name__)

_UTC = _tz.utc

router = APIRouter()


def _llm_config() -> dict:
    row = LLMConfig.singleton()
    return {
        "base_url": row.base_url,
        "api_key": decrypt_secret(row.api_key_encrypted),
        "model": row.model,
    }


def _retry_on_locked(action):
    """sqlite 并发写重试：locked 时退避三次（后台线程与请求线程都会碰库）。"""
    for attempt in range(3):
        try:
            return action()
        except OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 2:
                raise
            time.sleep(0.15 * (attempt + 1))


def _persist_factory(session_id: str):
    """把 A2A 任务的对话写进 ChatSession，这样页面上也能看到并接着聊。"""
    def persist(message: dict) -> None:
        if not message or not message.get("role"):
            return
        def action():
            with session_scope() as s:
                s.add(ChatMessage(session_id=session_id,
                                  role=message["role"], payload=message))
                s.execute(
                    sa_update(ChatSession)
                    .where(ChatSession.session_id == session_id)
                    .values(updated_at=utcnow()))
        _retry_on_locked(action)
    return persist


def _persist_task_run(snapshot: dict):
    """TaskStore 的写穿回调：任务快照落 AgentRun（断点续跑的持久化层）。

    可能跑在请求线程，也可能跑在 A2A 执行线程——locked 重试见 _retry_on_locked。
    """
    checkpoint = snapshot.get("checkpoint") or {}
    values = {
        "kind": "a2a",
        "session_id": (snapshot.get("context_id") or "")[:64],
        "state": snapshot.get("state") or "running",
        "error": snapshot.get("error") or "",
        "iteration": int(checkpoint.get("iteration") or 0),
        "usage": checkpoint.get("usage") or {},
        "artifacts": snapshot.get("artifacts") or [],
        "checkpoint": checkpoint,
        "history": snapshot.get("history") or [],
        "status_message": snapshot.get("status_message"),
    }

    def action():
        with session_scope() as s:
            row = s.scalars(
                select(AgentRun).where(AgentRun.run_id == snapshot["task_id"])).first()
            if row is None:
                s.add(AgentRun(run_id=snapshot["task_id"], **values))
            else:
                s.execute(sa_update(AgentRun).where(AgentRun.id == row.id)
                          .values(**values))
    _retry_on_locked(action)


def _load_task_runs() -> list[dict]:
    """TaskStore 的水合回调：把库里的 A2A 任务快照读回来。

    重启后 GetTask / ListTasks 仍能查到旧任务；被打断的状态由启动清扫
    （glassbox/app.py 的 lifespan）改成 interrupted，这里只读不写。
    """
    try:
        with session_scope() as s:
            rows = list(s.scalars(
                select(AgentRun).where(AgentRun.kind == "a2a")
                .order_by(AgentRun.updated_at.desc()).limit(200)))
    except Exception:
        logger.exception("读取 A2A 任务快照失败")
        return []

    snapshots = []
    for row in rows:
        # Django 时代 ORM 返回的是 aware UTC datetime，.timestamp() 直接可用；
        # SQLAlchemy 拿到的是 naive，必须按 UTC 补时区，否则差一个时区
        created = row.created_at.replace(tzinfo=_UTC) if row.created_at else None
        updated = row.updated_at.replace(tzinfo=_UTC) if row.updated_at else None
        snapshots.append({
            "task_id": row.run_id,
            "context_id": row.session_id,
            "state": row.state,
            "status_message": row.status_message,
            "artifacts": row.artifacts or [],
            "history": row.history or [],
            "error": row.error or "",
            "checkpoint": row.checkpoint or {},
            "created_at": created.timestamp() if created else None,
            "updated_at": updated.timestamp() if updated else None,
            "status_timestamp": (row.updated_at.strftime("%Y-%m-%dT%H:%M:%S.")
                                 + f"{row.updated_at.microsecond // 1000:03d}Z"
                                 ) if row.updated_at else None,
        })
    return snapshots


# 进程内共享的任务表单例：所有请求复用，重启前落库的任务可水合回来
STORE = TaskStore(persist=_persist_task_run, load_all=_load_task_runs)


_RUNNERS: dict[str, TaskRunner] = {}


def _runner_for(session_id: str) -> TaskRunner:
    """每个会话一个 runner。

    之前用一个全局 runner + "当前会话"全局变量，并发请求时会把 A 的对话
    写进 B 的会话（串话）。改成按 session_id 缓存 runner：落库回调绑定在
    runner 上，任务归属就固定了。
    """
    runner = _RUNNERS.get(session_id)
    if runner is None:
        runner = TaskRunner(
            STORE,
            llm_config=_llm_config(),
            # 接 list 参数：specs 由请求线程读好再传进来（见 TaskRunner.start）
            mcp_hub_factory=lambda specs=None: MCPHub(
                specs=specs if specs is not None else [],
                timeout=15.0),
            on_persist=_persist_factory(session_id),
            # 后台执行线程的日志关联：任务开始时把 task_id/context_id 写进
            # 日志上下文。后台日志不带 HTTP 的 request_id（任务活得比请求久）
            log_context_setup=lambda task: update_log_context(
                task_id=task.task_id, session_id=task.context_id),
        )
        _RUNNERS[session_id] = runner
    return runner


def _mcp_specs() -> list:
    """在当前线程读出 MCP 配置。读库必须发生在发起请求的线程里。

    后台执行线程去 load_specs() 会读数据库；sqlite 在另一个线程读，
    碰上写事务就是 "database table is locked"。这里读好再交给线程，
    读失败也不该让任务挂掉：退化成"没有 MCP 工具"。
    """
    from agent_engine.mcp.config import load_specs

    try:
        return load_specs(db_specs=load_db_specs())
    except Exception as exc:
        logger.warning("读取 MCP 配置失败，本次任务不带 MCP 工具：%s", exc)
        return []


@router.get("/agent-card.json")
async def agent_card(request: Request):
    """AgentCard：给外部 agent 做能力发现。"""
    return json_response(await run_in_threadpool(_agent_card_payload, request),
                         ensure_ascii=False)


def _agent_card_payload(request) -> dict:
    row = LLMConfig.singleton()
    model = row.model or ""

    from agent_engine.tools.registry import build_tools_schema

    tool_names = [t["function"]["name"] for t in build_tools_schema()]

    # MCP 技能无法在 AgentCard 里"连上再列工具"：拉卡片是发现阶段的轻请求，
    # 每次都 spawn 子进程既慢又吵。这里按已配置的服务名查内置目录拿到**真实工具名**，
    # 让 build_agent_card 的技能推导能匹配上（占位名匹配不到任何规则）。
    try:
        from agent_engine.mcp.config import load_specs
        from agent_engine.mcp.servers import builtin_specs

        catalog = {item["name"]: item.get("tools", []) for item in builtin_specs()}
        for spec in load_specs(db_specs=load_db_specs()):
            for tool in catalog.get(spec.name, []):
                tool_names.append(f"{spec.name}__{tool}")
    except Exception as exc:  # 卡片生成不该因为配置读不出来而失败
        logger.warning("AgentCard 读取 MCP 配置失败：%s", exc)

    return proto.build_agent_card(
        base_url=str(request.base_url),
        model_name=model,
        tool_names=tool_names,
        # 卡片只说"能做什么"；"怎么连我"放在文档地址里，客户端不用猜
        documentation_url=str(request.base_url) + "a2a/guide",
    )


@router.get("/a2a/guide")
async def connection_guide(request: Request):
    """GET /a2a/guide：怎么规范地连上这个本地 agent。"""
    guide = await run_in_threadpool(
        proto.build_connection_guide, str(request.base_url))
    return json_response(guide, ensure_ascii=False)


@router.get("/.well-known/agent-card.json")
async def a2a_well_known(request: Request):
    """规范推荐位置：/.well-known/agent-card.json，重定向到正式地址。"""
    return RedirectResponse("/agent-card.json", status_code=301)


def _check_version(headers, request_id=None):
    """校验 A2A-Version 头。

    v1.0 §7.1：客户端必须带这个头；空头按 0.3 客户端对待。本服务只实现
    1.0 语义，缺头时放行（宽松，兼容最小客户端），但 guide 里要求带。

    request_id 传进来是为了让版本错误也回显 id —— 否则 JSON-RPC 客户端
    收到一条 id=null 的错误，无法和自己发出去的请求对上号。
    """
    version = (headers.get("A2A-Version") or "").strip()
    if not version:
        return None  # 缺头放行
    # 规范要求 Major.Minor；主号不同就是不兼容版本
    if version.split(".")[0] != proto.PROTOCOL_MAJOR_MINOR.split(".")[0]:
        return proto.rpc_error(
            request_id, proto.ERROR_VERSION_NOT_SUPPORTED,
            f"不支持的 A2A 版本：{version}；本服务支持 {proto.PROTOCOL_MAJOR_MINOR}",
            [proto.error_info("VERSION_NOT_SUPPORTED", metadata={
                "requested": version, "supported": proto.PROTOCOL_MAJOR_MINOR})],
        )
    return None


@router.post("/a2a")
async def a2a_endpoint(request: Request):
    """JSON-RPC 2.0 端点。阻塞等待（runner.wait 最长 180 秒）放线程池执行。"""
    body = await request.body()
    headers = request.headers
    return await run_in_threadpool(_dispatch, headers, body)


@router.get("/a2a")
async def a2a_wrong_method(request: Request):
    return json_response(
        {"error": "A2A 端点只接受 POST（JSON-RPC 2.0）；发现请看 /agent-card.json，"
                  "连接方式请看 /a2a/guide"},
        status_code=405,
    )


def _dispatch(headers, body: bytes):
    try:
        payload = json.loads(body or b"{}")
    except json.JSONDecodeError:
        return json_response(proto.rpc_error(
            None, proto.ERROR_PARSE, "请求体不是合法 JSON"))

    # JSON-RPC 2.0 §4：请求体必须是对象。数组（批量）与字面量在这里直接拒掉，
    # 否则下面 payload.get 会抛 AttributeError 变成 500。
    # 本服务不实现批量请求（v1.0 也没要求），明确报 Invalid Request。
    if not isinstance(payload, dict):
        return json_response(proto.rpc_error(
            None, proto.ERROR_INVALID_REQUEST,
            "JSON-RPC 请求体必须是对象；本服务不支持批量请求"))

    # 版本校验放在解析之后：这样错误响应里能带回客户端自己的 id
    version_error = _check_version(headers, payload.get("id"))
    if version_error is not None:
        return json_response(version_error, status_code=200)

    request_id = payload.get("id")
    method = payload.get("method", "")
    params = payload.get("params") or {}
    if not isinstance(method, str) or not method:
        return json_response(proto.rpc_error(
            request_id, proto.ERROR_INVALID_REQUEST, "缺少 method 字段"))
    if not isinstance(params, dict):
        return json_response(proto.rpc_error(
            request_id, proto.ERROR_INVALID_PARAMS,
            "params 必须是对象（JSON-RPC 2.0 struct 形式）",
            [proto.bad_request([{"field": "params",
                                 "description": "本服务只接受按名传参的对象形式"}])]))

    canonical = proto.METHOD_ALIASES.get(method)
    if canonical is None:
        legacy = proto.LEGACY_METHODS.get(method)
        if legacy:
            return json_response(proto.rpc_error(
                request_id, proto.ERROR_METHOD_NOT_FOUND,
                f"方法名 {method} 属于 A2A 0.x；v1.0 已改名为 {legacy}",
                [proto.error_info("METHOD_RENAMED", metadata={
                    "requested": method, "useInstead": legacy})],
            ))
        return json_response(proto.rpc_error(
            request_id, proto.ERROR_METHOD_NOT_FOUND, f"不支持的方法：{method}"))

    # 请求级日志：只记方法与 JSON-RPC id，不记 params（里面是消息正文）
    logger.info("A2A 请求 %s", canonical,
                extra={"event": "a2a_request", "rpc_method": canonical,
                       "rpc_id": str(request_id)})

    try:
        if canonical == "SendMessage":
            return _handle_send(request_id, params, streaming=False)
        if canonical == "SendStreamingMessage":
            return _handle_send(request_id, params, streaming=True)
        if canonical == "GetTask":
            return _handle_task_get(request_id, params)
        if canonical == "ListTasks":
            return _handle_task_list(request_id, params)
        if canonical == "CancelTask":
            return _handle_task_cancel(request_id, params)
        if canonical == "SubscribeToTask":
            # 声明了 streaming=true，但流重订阅没做。这里必须报 -32004
            # 而不是"方法不存在"：能力在卡片里声明过，缺的是这一项操作。
            return json_response(proto.rpc_error(
                request_id, proto.ERROR_UNSUPPORTED_OPERATION,
                "本服务未实现 SubscribeToTask（流重订阅）；请用 GetTask 轮询",
                [proto.error_info("UNSUPPORTED_OPERATION", metadata={"method": canonical})],
            ))
        if canonical in proto.PUSH_NOTIFICATION_METHODS:
            # 卡片声明 pushNotifications=false（v1.0 §3.3.4 Capability Validation），
            # 相关的四个方法必须报 -32003，而不是当成不存在的方法。
            return json_response(proto.rpc_error(
                request_id, proto.ERROR_PUSH_NOT_SUPPORTED,
                "本服务不支持推送通知（capabilities.pushNotifications = false）",
                [proto.error_info("PUSH_NOTIFICATION_NOT_SUPPORTED",
                                  metadata={"method": canonical})],
            ))
        if canonical == "GetExtendedAgentCard":
            # 同理：extendedAgentCard=false 时规范要求 -32004 UnsupportedOperation。
            # 只有"声明支持但没配置"才是 -32007，本服务声明的是不支持。
            return json_response(proto.rpc_error(
                request_id, proto.ERROR_UNSUPPORTED_OPERATION,
                "本服务未配置扩展 AgentCard（capabilities.extendedAgentCard = false）",
                [proto.error_info("UNSUPPORTED_OPERATION", metadata={"method": canonical})],
            ))
    except Exception as exc:
        logger.exception("A2A 处理 %s 失败", method)
        return json_response(proto.rpc_error(
            request_id, proto.ERROR_INTERNAL, f"{type(exc).__name__}: {exc}"))

    return json_response(proto.rpc_error(
        request_id, proto.ERROR_METHOD_NOT_FOUND, f"不支持的方法：{method}"))


def _optional_int(params: dict, key: str, request_id, *, minimum: int = 0):
    """取可选的整型参数；给了但不合法时报 InvalidParams 而不是 500。

    返回 (value, error)。value 为 None 表示没给（沿用"不限制"语义）。
    """
    raw = params.get(key)
    if raw is None:
        return None, None
    # bool 是 int 的子类，得先挡掉，否则 True 会被当成 1
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < minimum:
        return None, proto.rpc_error(
            request_id, proto.ERROR_INVALID_PARAMS,
            f"{key} 必须是不小于 {minimum} 的整数",
            [proto.bad_request([{"field": key,
                                 "description": f"收到 {raw!r}，期望整数 ≥ {minimum}"}])])
    return raw, None


def _extract_approval_decision(message: dict) -> bool | None:
    """从消息 parts 里提取审批决策：data part {"approved": bool}；没有则 None。"""
    for part in message.get("parts") or []:
        if isinstance(part, dict) and isinstance(part.get("data"), dict):
            approved = part["data"].get("approved")
            if isinstance(approved, bool):
                return approved
    return None


def _prepare_task(request_id, params: dict):
    """解析 message、确定 session（= contextId），必要时建档。

    返回 (task, payload, error)。payload 两种形状：
    - 新任务：{"mode": "new", "user_text", "history"}
    - 续写：  {"mode": "resume", "resume_point", "extra_user_message"}
      resume_point 是落库的检查点（决策已写进 awaiting）；
      extra_user_message 是文本续写时要追加的新指令（决策续写为 None）。
    """
    message = params.get("message")
    if not isinstance(message, dict):
        return None, None, proto.rpc_error(
            request_id, proto.ERROR_INVALID_PARAMS,
            "缺少 message（SendMessageRequest.message 是必填）",
            [proto.bad_request([{"field": "message",
                                 "description": "必须是一个 Message 对象"}])])

    user_text = proto.extract_text(message)
    decision = _extract_approval_decision(message)
    if not user_text and decision is None:
        return None, None, proto.rpc_error(
            request_id, proto.ERROR_INVALID_PARAMS,
            "message.parts 里没有可处理的文本内容",
            [proto.bad_request([{
                "field": "message.parts",
                "description": "至少需要一个带 text 或 data 成员的 part",
            }])],
        )

    # v1.0 §3.4.3 多轮：带 taskId 表示"继续这个任务"。支持两种续写：
    # - 任务暂停等确认（INPUT_REQUIRED）：data part {"approved": bool} 做
    #   决策，或发文本（= 拒绝挂起的调用 + 追加新指令）；
    # - 服务重启被打断的任务：发文本从断点继续（已完成的工具不重跑）。
    # 其余状态仍然拒绝，且绝不能悄悄换成新任务：客户端会以为接上了
    # 上一轮，实际拿到的是一个空历史的新任务。多轮对话请复用 contextId。
    existing = None
    task_id = message.get("taskId")
    if task_id:
        existing = STORE.get(task_id)
        if existing is None:
            return None, None, proto.rpc_error(
                request_id, proto.ERROR_TASK_NOT_FOUND, f"任务不存在：{task_id}",
                [proto.error_info("TASK_NOT_FOUND", metadata={"taskId": str(task_id)})])
        # 参数校验先于状态判断（规范：先校验输入再处理）
        claimed = message.get("contextId")
        if claimed and claimed != existing.context_id:
            return None, None, proto.rpc_error(
                request_id, proto.ERROR_INVALID_PARAMS,
                "message.contextId 与 taskId 所属的 contextId 不一致",
                [proto.bad_request([{
                    "field": "message.contextId",
                    "description": f"该 taskId 属于 {existing.context_id}，收到 {claimed}",
                }])])
        if existing.terminal:
            return None, None, proto.rpc_error(
                request_id, proto.ERROR_UNSUPPORTED_OPERATION,
                f"任务已结束（{existing.state}），不能再接收消息；"
                "请用它的 contextId 开启新一轮",
                [proto.error_info("UNSUPPORTED_OPERATION",
                                  metadata={"taskId": task_id, "state": existing.state,
                                            "hint": "改用 contextId 续聊，不要带 taskId"})])
        if existing.state not in proto.INTERRUPTED_STATES:
            return None, None, proto.rpc_error(
                request_id, proto.ERROR_UNSUPPORTED_OPERATION,
                "任务正在执行中，不能追加消息；等它进入 INPUT_REQUIRED（等确认）"
                "后再操作，或用它的 contextId 开启新一轮",
                [proto.error_info("UNSUPPORTED_OPERATION",
                                  metadata={"taskId": task_id, "state": existing.state,
                                            "hint": "可先 CancelTask，再用 contextId 开新任务"})])

        # ---------- 可续写（INPUT_REQUIRED：暂停等确认 / 重启中断） ----------
        checkpoint = dict(existing.checkpoint or {})
        if decision is not None:
            awaiting = checkpoint.get("awaiting")
            if not awaiting:
                return None, None, proto.rpc_error(
                    request_id, proto.ERROR_INVALID_PARAMS,
                    "该任务没有挂起的工具调用，不需要决策；直接发文本消息续跑",
                    [proto.bad_request([{
                        "field": "message.parts",
                        "description": 'data part {"approved": ...} 只在任务暂停等确认时有效',
                    }])])
            # 决策写进恢复点，不追加用户消息。同步把任务标回 WORKING：
            # 并发的第二个续写请求会看到非 INPUT_REQUIRED 状态而被拒绝
            awaiting["decision"] = decision
            existing.set_state(proto.WORKING)
            STORE.save(existing)
            return existing, {"mode": "resume", "resume_point": checkpoint,
                              "extra_user_message": None}, None

        # 文本续写：挂起的工具调用按拒绝处理（恢复点里标记），文本作为
        # 新指令追加——由引擎等工具批次补完之后插进正确位置
        if checkpoint.get("awaiting"):
            checkpoint["awaiting"]["decision"] = False
        existing.set_state(proto.WORKING)
        STORE.save(existing)
        return existing, {"mode": "resume", "resume_point": checkpoint,
                          "extra_user_message": {"role": "user", "content": user_text}}, None

    if not user_text:
        # 只有决策却没带 taskId：决策必须指明是哪个任务的挂起调用
        return None, None, proto.rpc_error(
            request_id, proto.ERROR_INVALID_PARAMS,
            "审批决策必须带 message.taskId（指出是哪个任务的挂起调用）",
            [proto.bad_request([{
                "field": "message.taskId",
                "description": 'data part {"approved": ...} 需要与 taskId 同发',
            }])])

    # v1.0：contextId 在 message 上，不再有 params.contextId
    context_id = message.get("contextId") or params.get("contextId") or proto.new_id("ctx")

    # contextId → ChatSession：让外部 agent 的对话也能在页面上接着聊
    with session_scope() as s:
        session = s.scalars(
            select(ChatSession).where(ChatSession.session_id == context_id[:64])).first()
        if session is None:
            session = ChatSession(session_id=context_id[:64], title=user_text[:80])
            s.add(session)
        elif not session.title:
            session.title = user_text[:80]

    # 历史：该会话已有消息，作为多轮上下文。
    # 与网页聊天共用同一套压缩逻辑（chat/history.py）：超预算先压一次最老的，
    # 再取「摘要 + 覆盖点之后」的那份视图。ChatMessage 里仍是完整原文。
    try:
        maybe_compact(session.session_id, _llm_config())
    except Exception:                       # 压缩失败不影响任务本身
        logger.warning("上下文压缩失败，按未压缩继续", exc_info=True)
    history = load_for_model(session.session_id)

    task = STORE.create(context_id=session.session_id, message={
        "messageId": message.get("messageId") or proto.new_id("msg"),
        "role": proto.ROLE_USER,
        "parts": message.get("parts") or [proto.text_part(user_text)],
        "contextId": session.session_id,
    })
    return task, {"mode": "new", "user_text": user_text, "history": history}, None


def _handle_send(request_id, params: dict, streaming: bool):
    task, prepared, error = _prepare_task(request_id, params)
    if error:
        return json_response(error)

    # 任务级关联 ID：本请求线程（含后续续写/取消）与 runner 线程（经
    # log_context_setup）都带 task_id/session_id
    update_log_context(task_id=task.task_id, session_id=task.context_id)
    logger.info("A2A 任务开始（%s）", prepared.get("mode") or "new",
                extra={"event": "a2a_task_started", "task_id": task.task_id})

    runner = _runner_for(task.context_id)
    # runner 按会话缓存，但 LLM 配置可能在【设置】里改过：每次发送都刷新，
    # 否则改完配置还要重启服务才生效（网页聊天那边是每次现读的）。
    runner.llm_config = _llm_config()
    # 配置读在请求线程；建连留给执行线程
    specs = _mcp_specs()

    configuration = params.get("configuration") or {}
    if not isinstance(configuration, dict):
        return json_response(proto.rpc_error(
            request_id, proto.ERROR_INVALID_PARAMS, "configuration 必须是对象"))
    # historyLength 是 optional int32：类型错了要报 InvalidParams，不能 500
    history_length, error = _optional_int(configuration, "historyLength", request_id)
    if error:
        return json_response(error)
    return_immediately = bool(configuration.get("returnImmediately"))

    # 统一在这里起线程（新建 / 续写），流式的 generator 只负责观测推送。
    # 续写的历史从会话消息重建：对话本体一直逐条落库在 ChatMessage，
    # 已完成的消息不需要也不应该重跑。
    if prepared["mode"] == "resume":
        history = load_for_model(task.context_id)
        runner.start_resume(task, prepared["resume_point"], history,
                            extra_user_message=prepared["extra_user_message"],
                            mcp_specs=specs)
    else:
        runner.start(task, prepared["user_text"], prepared["history"], mcp_specs=specs)

    if not streaming:
        if return_immediately:
            return json_response(proto.rpc_result(request_id, {
                "task": task.to_dict(history_length)}))
        runner.wait(task, timeout=180)
        # v1.0：SendMessageResponse 是 oneof {task, message}，直接给 task
        return json_response(proto.rpc_result(request_id, {
            "task": task.to_dict(history_length)}))

    # 流式：SSE，每条 data 是一个完整 JSON-RPC 响应，result 是 StreamResponse
    def stream():
        def envelope(payload: dict) -> str:
            return "data: " + json.dumps(
                proto.rpc_result(request_id, payload), ensure_ascii=False) + "\n\n"

        yield envelope(proto.stream_task(task, history_length))

        last_state = None
        last_history_len = len(task.history)
        # 推过的 artifact 数量用游标记，**不能**删 task.artifacts：
        # artifact 是任务产物，删了之后 GetTask 就永远查不到（曾是个真 bug）
        sent_artifacts = 0
        started = time.time()

        while time.time() - started < 300:
            if task.cancel_requested and not task.terminal:
                task.set_state(proto.CANCELED)
                STORE.save(task)

            # 顺序：过程消息 -> artifact -> 状态。
            #
            # 1) 过程消息（"调用工具 X"）**不**用 `message` 事件推：官方 a2a-sdk 的
            #    `_process_stream` 里写着 `if HasField('message'): return`，
            #    收到 message 就认为流结束，把答案一起丢掉。规范也明确
            #    「Messages SHOULD NOT be used to deliver task outputs」，
            #    过程信息属于 Status Messages，挂在 `status.message` 上。
            # 2) artifact 必须排在终态之前：v1.0 没有 `final`，客户端收到终态就关流。
            while last_history_len < len(task.history):
                progress = task.history[last_history_len]
                last_history_len += 1
                yield envelope(proto.stream_status(task, message=progress))

            while sent_artifacts < len(task.artifacts):
                yield envelope(proto.stream_artifact(task, task.artifacts[sent_artifacts]))
                sent_artifacts += 1

            if task.state != last_state:
                last_state = task.state
                yield envelope(proto.stream_status(task))

            if task.terminal:
                break
            time.sleep(0.15)

        # 收尾：确保客户端一定收到终态
        if not task.terminal:
            task.set_state(proto.FAILED, proto.agent_message(
                "任务超时未完成", task_id=task.task_id, context_id=task.context_id))
            STORE.save(task)
            yield envelope(proto.stream_status(task))

    response = StreamingResponse(_sse_body(stream()), media_type="text/event-stream")
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Accel-Buffering"] = "no"
    return response


def _handle_task_get(request_id, params: dict):
    task_id = params.get("id") or params.get("taskId")
    task = STORE.get(task_id) if task_id else None
    if task is None:
        return json_response(proto.rpc_error(
            request_id, proto.ERROR_TASK_NOT_FOUND, f"任务不存在：{task_id}",
            [proto.error_info("TASK_NOT_FOUND", metadata={"taskId": str(task_id)})]))
    history_length, error = _optional_int(params, "historyLength", request_id)
    if error:
        return json_response(error)
    return json_response(proto.rpc_result(request_id, task.to_dict(history_length)))


def _handle_task_list(request_id, params: dict):
    """v1.0 的 ListTasks：游标分页，返回 {tasks, nextPageToken, pageSize, totalSize}。"""
    context_id = params.get("contextId")
    status = params.get("status")
    if status is not None and status not in proto.ALL_STATES:
        return json_response(proto.rpc_error(
            request_id, proto.ERROR_INVALID_PARAMS, f"status 不是合法的 TaskState：{status}",
            [proto.bad_request([{"field": "status",
                                 "description": "取值见 TaskState 枚举，例如 TASK_STATE_WORKING"}])]))
    tasks = STORE.list(context_id)
    if status:
        tasks = [t for t in tasks if t.state == status]

    total = len(tasks)

    page_size, error = _optional_int(params, "pageSize", request_id, minimum=1)
    if error:
        return json_response(error)
    # proto 注释：缺省 50，最小 1，最大 100；超界按边界截断而不是报错
    page_size = max(1, min(page_size or 50, 100))

    # 游标 = 上一页最后一条的偏移量（本项目任务量小，偏移足够；真上规模要换稳定游标）
    offset = 0
    token = params.get("pageToken")
    if token:
        try:
            offset = max(0, int(token))
        except (TypeError, ValueError):
            return json_response(proto.rpc_error(
                request_id, proto.ERROR_INVALID_PARAMS, f"pageToken 不合法：{token}",
                [proto.bad_request([{"field": "pageToken",
                                     "description": "必须是上一页返回的 nextPageToken"}])]))

    page = tasks[offset:offset + page_size]
    next_offset = offset + len(page)
    history_length, error = _optional_int(params, "historyLength", request_id)
    if error:
        return json_response(error)
    # v1.0：includeArtifacts 默认 false，且此时必须**整字段省略**（见 to_dict）
    include_artifacts = bool(params.get("includeArtifacts"))

    return json_response(proto.rpc_result(request_id, {
        "tasks": [t.to_dict(history_length, include_artifacts=include_artifacts) for t in page],
        "nextPageToken": str(next_offset) if next_offset < total else "",
        "pageSize": page_size,
        "totalSize": total,
    }))


def _handle_task_cancel(request_id, params: dict):
    task_id = params.get("id") or params.get("taskId")
    task = STORE.get(task_id) if task_id else None
    if task is None:
        return json_response(proto.rpc_error(
            request_id, proto.ERROR_TASK_NOT_FOUND, f"任务不存在：{task_id}",
            [proto.error_info("TASK_NOT_FOUND", metadata={"taskId": str(task_id)})]))
    if task.terminal:
        return json_response(proto.rpc_error(
            request_id, proto.ERROR_TASK_NOT_CANCELABLE,
            f"任务已结束（{task.state}），无法取消",
            [proto.error_info("TASK_NOT_CANCELABLE", metadata={"taskId": task.task_id,
                                                              "state": task.state})]))

    task.cancel_requested = True
    task.set_state(proto.CANCELED, proto.agent_message(
        "任务已按请求取消。", task_id=task.task_id, context_id=task.context_id))
    # 执行线程可能已经退出（如暂停等确认的任务），写穿保证取消状态落库
    STORE.save(task)
    return json_response(proto.rpc_result(request_id, task.to_dict()))
