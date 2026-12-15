"""一次运行的中断与恢复：待确认的计划、断点续跑、规划模式。"""
import logging

from fastapi import APIRouter, Body, Request
from sqlalchemy import select, update

from agent_engine.graph.checkpoint import CHECKPOINT_VERSION, ResumePoint
from agent_engine.graph.planner import MODES as ORCHESTRATION_MODES, _normalize_steps
from glassbox.logging_kit import update_log_context

from ..crypto import decrypt_secret
from ..db import session_scope, utcnow
from ..history import load_for_model
from ..models import AgentRun, ChatSession, LLMConfig, SkillMode, load_db_specs
from .responses import json_response
from .stream import _stream_agent_run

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


@router.post("/chat/runs/resume")
async def resume_run(request: Request, data: dict = Body(default={})):
    """POST /chat/runs/resume {"run_id"}：从断点恢复一次被中断的运行。

    手动触发（页面上的「继续执行」按钮）而不是重启后自动拉起：续跑要花
    token，什么时候花由人决定。可恢复的状态：interrupted（中断，含取消
    与进程重启）、awaiting_input（暂停等确认）。

    恢复不追加新消息：历史从 ChatMessage 重建，引擎按落库的检查点接着跑
    ——没结果的工具补跑，已完成的不重复执行。返回 SSE 流，事件格式与
    /chat/stream 完全一致，前端按普通一轮渲染即可。
    """
    run_id = str(data.get("run_id", ""))[:64].strip()
    if not run_id:
        return json_response({"error": "run_id 不能为空"}, status_code=400)
    run, error = _resumable_run(run_id)
    if error is not None:
        return error
    run_session = _session_of(run.session_id)
    return _resume_response(run, llm_config=_llm_config(),
                            resume=resume_point_of(run),
                            mode=run_session.orchestration if run_session else "auto")


@router.post("/chat/runs/plan-confirm")
async def plan_confirm(request: Request, data: dict = Body(default={})):
    """POST /chat/runs/plan-confirm {"run_id", "approved", "steps"?}：对一份待确认的计划表态。

    - approved=true：按确认后的计划接着执行。steps 可选——用户在卡片上改过的步骤
      （增删改标题/说明/依赖）；没传就用原计划。改过的步骤要重新过一遍校验
      （id 唯一、依赖成环、不超过上限），不合法直接 400，不替用户猜。
    - approved=false：不按计划走，退回普通循环回答这一条。

    返回 SSE 流，事件格式与 /chat/stream 一致。只有"等确认"状态下的运行能调；
    调用后运行不再可确认（防重复提交）。
    """
    run_id = str(data.get("run_id", ""))[:64].strip()
    if not run_id:
        return json_response({"error": "run_id 不能为空"}, status_code=400)
    run, error = _resumable_run(run_id)
    if error is not None:
        return error
    ckpt = dict(run.checkpoint or {})
    plan = ckpt.get("plan") or {}
    ckpt.setdefault("v", CHECKPOINT_VERSION)
    ckpt.setdefault("iteration", run.iteration or 1)
    ckpt.setdefault("usage", run.usage or {})
    if plan.get("phase") != "confirm":
        return json_response({"error": "该运行没有待确认的计划"}, status_code=409)

    if data.get("approved") is True:
        if data.get("steps") is not None:
            steps = _normalize_steps(data.get("steps"), strict=True)
            if steps is None:
                return json_response({"error": "计划不合法：每步需要有 id 和标题，依赖只能指向"
                                               "排在前面的步骤（不能成环），且不超过步数上限"},
                                     status_code=400)
            plan["steps"] = steps
        plan["phase"] = "execute"
    else:
        plan["phase"] = "direct"
    ckpt["plan"] = plan
    run_checkpoint = ckpt
    with session_scope() as s:
        s.execute(update(AgentRun).where(AgentRun.id == run.id)
                  .values(checkpoint=ckpt, updated_at=utcnow()))
    logger.info("计划确认: %s", "执行" if plan["phase"] == "execute" else "退回普通循环",
                extra={"event": "plan_confirmed", "approved": plan["phase"] == "execute",
                       "steps": len(plan.get("steps") or [])})
    run_session = _session_of(run.session_id)
    return _resume_response(run, llm_config=_llm_config(),
                            resume=ResumePoint.from_dict(run_checkpoint),
                            mode=run_session.orchestration if run_session else "auto")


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


def _session_of(session_id: str):
    with session_scope() as s:
        return s.scalars(
            select(ChatSession).where(ChatSession.session_id == session_id)).first()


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
    with session_scope() as s:
        run = s.scalars(select(AgentRun).where(AgentRun.run_id == run_id)).first()
    if run is None:
        return None, json_response({"error": "运行不存在"}, status_code=404)
    if run.kind != "chat":
        return None, json_response(
            {"error": "A2A 任务请带 taskId 发消息恢复，不走这个端点"}, status_code=400)
    if run.state not in AgentRun.RESUMABLE_STATES:
        return None, json_response({"error": f"运行状态为 {run.state}，不可恢复"}, status_code=409)
    latest = AgentRun.resumable_for(run.session_id)
    if latest is None or latest.run_id != run.run_id:
        return None, json_response(
            {"error": "该断点已不是会话里最新的动静，不能恢复"}, status_code=409)
    return run, None


def _resume_response(run, *, llm_config: dict, resume, mode: str):
    # 历史照 chat_stream 的口径重建（摘要 + 覆盖点之后），但不再追加新
    # 用户消息、也不再触发压缩——压缩是发起那一轮之前做的事，恢复只用结果。
    update_log_context(session_id=run.session_id)
    history_messages = load_for_model(run.session_id)
    return _stream_agent_run(session_id=run.session_id, llm_config=llm_config,
                             history_messages=history_messages,
                             run_row=run, resume=resume,
                             skill_mode_resolver=SkillMode.mode_for, mode=mode,
                             mcp_specs=load_db_specs_safe())


def load_db_specs_safe():
    """请求线程读 MCP specs（数据库 + 文件合并），交给工作线程用。"""
    from agent_engine.mcp.config import load_specs
    try:
        return load_specs(db_specs=load_db_specs())
    except Exception:
        logger.warning("读取 MCP 配置失败，本次恢复不带 MCP 工具", exc_info=True)
        return []
