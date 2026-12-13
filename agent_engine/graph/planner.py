"""规划模式（plan-and-execute）：先拆步骤，再逐步执行，出错回头重规划。

与 run_agent 平级的编排器：run_agent 原样保留，充当"步骤执行器"。

    用户消息
      │ 自动档：判断要不要拆分 ──否──▶ 直接 run_agent（原行为）
      ▼
    规划调用（不带工具）→ 步骤清单
      ▼
    yield plan + paused            ← 停下，等用户确认 / 改步骤
      ▼ 宿主带确认后的计划续跑
    调度：就绪步骤（≤ MAX_PARALLEL_STEPS 个）各起一个线程跑 run_agent
      │ finish_step(done)                → 标记完成
      │ finish_step(blocked/replan)      → 取消同批 → 重规划（≤ MAX_REPLANS 次）
      ▼
    全部完成 → 汇总 → 最终回答 → done

几条不变量：

- **规划者不碰工具。** 规划/判断/重规划/汇总都是不带工具的纯文本调用；所有执行
  都走 run_agent，所以 MCP 工具确认、写文件确认原样生效，规划器绕不过去。
- **每个步骤是独立上下文。** 步骤执行器只看"原始请求 + 整份计划 + 本步骤说明 +
  前置步骤的结果摘要"，它的消息不进主对话历史——两个步骤的消息交错落库会让
  tool_calls 与结果错位，下次请求被接口拒绝。宿主也不要持久化步骤产出的
  message 事件（编排器不往外转发它们）。
- **计划状态存在检查点里。** 每次步骤状态变化都发一条带 plan 的 checkpoint，
  中断后宿主凭它续跑。

事件流形状与 run_agent 一致，外加：
- {"type":"plan","plan":{...},"reason":"initial|replan|step_update|direct"}
- 步骤执行器的事件带 "step_id"（thought/tool_start/tool_result/approval_*），
  text_delta 与 message 不转发。
"""
import copy
import json
import logging
import queue
import re
import threading
import time

from .. import config
from .react import CancelToken, _make_client, _is_cancelled, run_agent
from .checkpoint import ResumePoint, make_checkpoint
from ..memory.compaction import rule_digest
from ..tools.registry import build_tools_schema

MAX_PLAN_STEPS = 8        # 每份计划最多几步
MAX_PARALLEL_STEPS = 3    # 同时最多跑几步
MAX_REPLANS = 3           # 同一任务最多重规划几次（防止在两条路之间来回摇摆）

MODES = ("auto", "plan", "off")

# 计划阶段：confirm = 等用户确认首份计划；execute = 执行中；
# direct = 用户拒绝了计划，退回普通循环；finished = 已结束
PHASE_CONFIRM = "confirm"
PHASE_EXECUTE = "execute"
PHASE_DIRECT = "direct"

# 步骤状态
PENDING = "pending"
RUNNING = "running"
DONE = "done"
BLOCKED = "blocked"     # 走不通，等待重规划
SKIPPED = "skipped"     # 被重规划替换掉，或前置步骤没完成而无法执行

FINISH_TOOL = "finish_step"

# 日志只记元数据（步数/状态/耗时/token），不记计划正文与步骤内容
logger = logging.getLogger(__name__)

_TRACE_ARGS_CHARS = 300
_TRACE_RESULT_CHARS = 600
_ASK_MAX_TOKENS = 1500

_TRIAGE_PROMPT = """判断用户的这个请求是否值得拆成多个步骤、分步执行。
值得拆：需要多个不同工具、要产出多个结果、或明显是多阶段任务（例如"先查……再比较……最后写一份……"）。
不值得拆：闲聊、单个问题、一次工具调用就能解决的事。
只输出一个 JSON 对象，不要解释：{"plan": true} 或 {"plan": false}"""

_PLANNER_PROMPT = f"""你是任务规划器。把用户的请求拆成一份可以分步执行的计划。

规则：
1. {MAX_PLAN_STEPS} 步以内；一次工具调用能解决的事不要单独成一步
2. 每一步写成"执行者只看这一条就能动手"的说明：做什么、用什么工具、期望得到什么结果
3. 只有真的依赖前面步骤的产出时，才在 depends_on 里写那一步的 id；互不依赖的步骤会被并行执行，不要凭空加依赖
4. id 用 s1、s2……；只输出一个 JSON 对象，不要解释：
{{"steps":[{{"id":"s1","title":"一句话标题","detail":"具体说明","depends_on":[]}}]}}"""

_REPLANNER_PROMPT = f"""你是任务规划器。一份计划执行到一半，执行者发现实际情况与计划不符，需要你调整。
规则：
1. 已经完成的步骤必须原样保留（id、标题、说明都不要改），状态仍是 done
2. 只重排剩余工作：改掉走不通的步骤、补上遗漏的步骤、或换成更简单的做法；可以增删步骤，新步骤用新的 id
3. depends_on 只写仍然存在的步骤 id，且必须是排在前面的步骤；互不依赖的步骤会被并行执行
4. 最多 {MAX_PLAN_STEPS} 步；只输出一个 JSON 对象，不要解释：
{{"steps":[{{"id":"s1","title":"一句话标题","detail":"具体说明","depends_on":[],"status":"done"}}]}}"""

_SUMMARY_PROMPT = """一份计划已经执行完毕。请根据下面的信息，用用户的语言直接回答用户最初的请求。
要求：给出结果本身（数据、结论、产出的文件），不要复述计划或逐步汇报过程；
有步骤没完成或被跳过时，在最后明确说明是哪一步、为什么。"""


# ---------------------------------------------------------------------------
# 模型调用（不流式、不带工具）
# ---------------------------------------------------------------------------

class _LazyClient:
    """用到时才建模型客户端。

    建客户端本身可能失败（比如 httpx 构造异常）；放在 try 外面的话，一次失败的
    规划调用就不会退回普通循环，而是直接把整个运行炸掉。
    """

    def __init__(self, cfg: dict):
        self._cfg = cfg
        self._client = None

    def __call__(self):
        if self._client is None:
            self._client = _make_client(self._cfg["base_url"], self._cfg["api_key"])
        return self._client


def _ask(client, cfg: dict, system: str, user: str) -> tuple[str, dict]:
    """一次不带工具的纯文本调用，返回 (正文, usage)。usage 取不到时为空 dict。"""
    response = client().chat.completions.create(
        model=cfg["model"],
        messages=[{"role": "system", "content": system},
                  {"role": "user", "content": user}],
        stream=False,
        temperature=0,
        max_tokens=_ASK_MAX_TOKENS,
    )
    usage = getattr(response, "usage", None)
    usage_dict = {}
    if usage is not None:
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            usage_dict[key] = getattr(usage, key, 0) or 0
        usage_dict["cached_tokens"] = getattr(
            getattr(usage, "prompt_tokens_details", None), "cached_tokens", 0) or 0
    return response.choices[0].message.content or "", usage_dict


def _parse_json(text: str) -> dict | None:
    """容错地取出模型输出里的第一个 JSON 对象；取不到返回 None。

    模型常把 JSON 包在 ``` 围栏里，或前后带一句解释，所以先剥围栏、再找最外层花括号。
    """
    if not isinstance(text, str):
        return None
    text = re.sub(r"```(?:json)?", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _add_usage(total: dict, usage: dict | None) -> None:
    for key, value in (usage or {}).items():
        if isinstance(value, (int, float)):
            total[key] = total.get(key, 0) + value


def _clip(text, max_chars: int) -> str:
    text = str(text)
    return text if len(text) <= max_chars else text[:max_chars] + "…"


def _tool_catalog() -> str:
    """给规划器看的工具清单：只有名字和说明（它不执行任何工具）。"""
    lines = []
    for item in build_tools_schema():
        lines.append(f"- {item['function']['name']}：{_clip(item['function']['description'], 160)}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 计划的生成与校验
# ---------------------------------------------------------------------------

def _normalize_steps(raw, strict: bool = False) -> list[dict] | None:
    """模型给的步骤 -> 规范化的步骤列表；不合法返回 None。

    不合法指：不是列表、一步都没有、超过上限、id 重复或缺失。

    depends_on 里引用了不存在或排在后面的步骤：模型给的计划（strict=False）按
    "没有这个依赖"处理——顺手修掉比丢掉整份计划划算；用户改过的计划
    （strict=True）一律判不合法——他写的依赖被悄悄删掉，执行顺序就不是他
    认定的那个了。
    """
    if not isinstance(raw, list) or not raw:
        return None
    if len(raw) > MAX_PLAN_STEPS:
        return None
    steps, seen = [], set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            return None
        step_id = str(item.get("id") or "").strip()[:32]
        title = str(item.get("title") or "").strip()
        if not step_id or step_id in seen or not title:
            return None
        seen.add(step_id)
        depends = item.get("depends_on") or []
        depends = [str(d) for d in depends] if isinstance(depends, list) else []
        if strict and any(d not in seen for d in depends):
            return None
        steps.append({
            "id": step_id,
            "title": title[:200],
            "detail": str(item.get("detail") or "").strip()[:2000],
            "depends_on": sorted({d for d in depends if d in seen and d != step_id}),
            "status": DONE if item.get("status") == DONE else PENDING,
            "summary": str(item.get("summary") or "")[:2000] if item.get("status") == DONE else "",
            "trace": [],
        })
    # 只依赖前面的步骤，天然无环（自身与不存在的依赖在上面已经排除）
    return steps


def _request_text(messages: list[dict]) -> tuple[str, str]:
    """(本次的用户请求, 之前的对话背景)。背景压成规则摘要，控制体积。"""
    request, earlier = "", []
    for index, message in enumerate(messages):
        if message.get("role") == "user":
            request, earlier = str(message.get("content") or ""), messages[:index]
    background = rule_digest(earlier) if earlier else ""
    return request, background


def _plan_text(plan: dict, with_trace: bool = False) -> str:
    """计划渲染成给人/模型看的文本清单。"""
    lines = [f"目标：{plan['goal']}"]
    for step in plan["steps"]:
        mark = {"done": "完成", "running": "进行中", "blocked": "走不通",
                "skipped": "已跳过"}.get(step["status"], "待执行")
        deps = f"（依赖 {'、'.join(step['depends_on'])}）" if step["depends_on"] else ""
        line = f"{step['id']}. [{mark}] {step['title']}{deps}"
        if step["summary"]:
            line += f"\n   结果：{step['summary']}"
        lines.append(line)
    return "\n".join(lines)


def plan_event(plan: dict, reason: str) -> dict:
    """计划事件。发出去的是快照：计划对象之后还会被改，宿主落库的必须是发出那一刻的样子。"""
    return {"type": "plan", "plan": copy.deepcopy(plan), "reason": reason}


def _make_plan(goal: str, steps: list[dict], phase: str, replans: int = 0) -> dict:
    return {"goal": goal[:500], "phase": phase, "replans": replans, "steps": steps}


# ---------------------------------------------------------------------------
# MCP 连接的缓存视图
# ---------------------------------------------------------------------------

class _SharedHub:
    """让多个步骤执行器共用同一批 MCP 连接。

    run_agent 每次进入都会调 hub.connect_all()，而 MCPHub.connect_all 每调一次
    就新建一批连接、覆盖旧的。并行步骤各调一次会同时重连、漏掉旧连接。
    这里把结果缓存起来：第一次真正建连，之后直接复用。
    """

    def __init__(self, hub):
        self._hub = hub
        self._lock = threading.Lock()
        self._tools = None

    def connect_all(self) -> list[dict]:
        with self._lock:
            if self._tools is None:
                self._tools = self._hub.connect_all()
            return self._tools

    def __getattr__(self, name):
        return getattr(self._hub, name)


# ---------------------------------------------------------------------------
# 编排器
# ---------------------------------------------------------------------------

def run_planned(messages: list[dict], llm_config: dict | None = None, mcp_hub=None,
                cancel=None, approvals=None, skill_mode_resolver=None,
                resume=None, mode: str = "auto"):
    """规划模式的事件流。入参与 run_agent 对应项含义一致，另加：

    mode：auto（默认，模型判断要不要拆分）| plan（强制规划）| off（普通循环）。
    resume：恢复点。计划在 resume.plan 里，phase 决定从哪接着走：
    confirm = 还没确认过，重新发出计划并再次暂停；execute = 接着执行未完成的步骤
    （上次中断时正在跑的步骤重置为待执行）；direct = 用户拒绝了计划，走普通循环。
    """
    resume = resume if isinstance(resume, ResumePoint) else (
        ResumePoint.from_dict(resume) if resume else None)
    plan = dict(resume.plan) if resume is not None and resume.plan else None

    if mode not in MODES:
        mode = "auto"
    if mode == "off" or (plan is not None and plan.get("phase") == PHASE_DIRECT):
        if plan is not None:
            yield plan_event(plan, "direct")
        yield from _plain(messages, llm_config, mcp_hub, cancel, approvals,
                          skill_mode_resolver, resume)
        return

    cfg = config.get_config(llm_config)
    client = _LazyClient(cfg)
    usage = dict(resume.usage) if resume is not None and resume.usage else {}
    iterations = 0
    request, background = _request_text(messages)

    def checkpoint():
        """检查点载荷（不含 type）：checkpoint 事件与 paused 事件共用。"""
        nonlocal iterations
        return make_checkpoint(iterations + 1, usage, None, plan)

    if plan is None:
        # ---------- 判断与规划 ----------
        if mode == "auto":
            try:
                text, used = _ask(client, cfg, _TRIAGE_PROMPT, request)
            except Exception as e:
                text, used = "", {}
                logger.warning("拆分判断失败，按普通循环继续: %s", type(e).__name__)
            _add_usage(usage, used)
            wants = bool((_parse_json(text) or {}).get("plan"))
            logger.info("拆分判断: %s", "规划" if wants else "普通循环",
                        extra={"event": "plan_triage", "planned": wants})
            if not wants:
                yield from _plain(messages, llm_config, mcp_hub, cancel, approvals,
                                  skill_mode_resolver, None)
                return

        try:
            text, used = _ask(client, cfg, _PLANNER_PROMPT,
                              f"【可用的工具】\n{_tool_catalog()}\n\n"
                              + (f"【之前的对话背景】\n{background}\n\n" if background else "")
                              + f"【用户的请求】\n{request}")
        except Exception as e:
            text, used = "", {}
            logger.warning("规划调用失败，按普通循环继续: %s", type(e).__name__)
        _add_usage(usage, used)
        steps = _normalize_steps((_parse_json(text) or {}).get("steps"))
        if steps is None:
            # 规划不出一份合法的计划：退回普通循环，不让用户卡在这里
            yield from _plain(messages, llm_config, mcp_hub, cancel, approvals,
                              skill_mode_resolver, None)
            return
        plan = _make_plan(request, steps, PHASE_CONFIRM)
        logger.info("计划已生成", extra={"event": "plan_created", "steps": len(steps)})
        yield plan_event(plan, "initial")
        yield {"type": "checkpoint", **checkpoint()}
        yield {"type": "paused", **checkpoint()}
        return

    if plan.get("phase") == PHASE_CONFIRM:
        # 恢复时仍待确认（比如点了「继续执行」而不是确认）：再发一次计划并继续等
        yield plan_event(plan, "initial")
        yield {"type": "paused", **checkpoint()}
        return

    # ---------- 执行 ----------
    hub = _SharedHub(mcp_hub) if mcp_hub is not None else None
    for step in plan["steps"]:
        # 落库的计划可能来自更早的版本或缺字段：补齐默认值
        step.setdefault("summary", "")
        step.setdefault("trace", [])
        step.setdefault("depends_on", [])
        if step["status"] == RUNNING:
            # 上次中断在半途：这一步从头再来（已产生的副作用可能重复一次）
            step["status"] = PENDING
            step["summary"] = ""
            step["trace"] = []
            step["rerun"] = True

    while True:
        outcome = yield from _run_ready(plan, messages, cfg, client, hub, cancel,
                                        approvals, skill_mode_resolver, background)
        iterations += outcome.pop("iterations")
        _add_usage(usage, outcome.pop("usage"))
        if outcome["cancelled"]:
            yield {"type": "cancelled", "content": ""}
            return
        if outcome["problem"] is None:
            # 没有可执行的了：剩下的待执行步骤都是前置没完成、走不到的，标成跳过
            # 这一步都没跑（剩下的都走不到）或没有待执行的了：收尾
            if not outcome["ran"] or not any(s["status"] == PENDING for s in plan["steps"]):
                for step in plan["steps"]:
                    if step["status"] in (PENDING, BLOCKED):
                        step["status"] = SKIPPED
                plan["phase"] = "finished"
            yield plan_event(plan, "step_update")
            yield {"type": "checkpoint", **checkpoint()}
            if plan["phase"] == "finished":
                break
            continue
        # 需要重规划
        reason, step_id = outcome["problem"]
        if plan["replans"] >= MAX_REPLANS:
            yield {"type": "error", "message": _stalled_report(plan, step_id, reason)}
            return
        steps = None
        try:
            text, used = _ask(client, cfg, _REPLANNER_PROMPT,
                              f"【用户的请求】\n{request}\n\n【当前计划】\n{_plan_text(plan)}\n\n"
                              f"【执行者在步骤 {step_id} 发现的问题】\n{reason}")
        except Exception as e:
            text, used = "", {}
            logger.warning("重规划调用失败: %s", type(e).__name__)
        _add_usage(usage, used)
        new_steps = _normalize_steps((_parse_json(text) or {}).get("steps"))
        if new_steps is not None:
            plan["steps"] = _merge_replan(plan["steps"], new_steps)
            plan["replans"] += 1
            logger.warning("重新规划（第 %s 次）: 步骤 %s", plan["replans"], step_id,
                           extra={"event": "plan_replan", "replans": plan["replans"],
                                  "step_id": step_id})
            yield plan_event(plan, "replan")
            yield {"type": "checkpoint", **checkpoint()}
        else:
            yield {"type": "error", "message": _stalled_report(plan, step_id, reason)}
            return

    # ---------- 汇总 ----------
    answer = ""
    try:
        answer, used = _ask(client, cfg, _SUMMARY_PROMPT,
                            f"【用户的请求】\n{request}\n\n"
                            + (f"【之前的对话背景】\n{background}\n\n" if background else "")
                            + f"【执行情况】\n{_plan_text(plan)}")
        _add_usage(usage, used)
    except Exception as e:
        logger.warning("汇总调用失败，用步骤结果拼一份: %s", type(e).__name__)
    if not answer.strip():
        parts = [f"{s['id']}. {s['title']}：{s['summary'] or '（无结果）'}"
                 for s in plan["steps"]]
        answer = "各步骤结果：\n" + "\n".join(parts)
    yield {"type": "text_delta", "content": answer}
    yield {"type": "done", "content": answer, "usage": usage}


def _log_context_snapshot() -> dict:
    """当前线程的日志关联 ID（没有宿主的日志基建时为空 dict）。"""
    try:
        from glassbox.logging_kit import _CONTEXT_VARS
    except ImportError:
        return {}
    return {name: var.get() for name, var in _CONTEXT_VARS.items()}


def _restore_log_context(ids: dict) -> None:
    if ids:
        from glassbox.logging_kit import update_log_context
        update_log_context(**ids)


def _plain(messages, llm_config, mcp_hub, cancel, approvals, skill_mode_resolver, resume):
    """退回普通循环。resume 原样交给 run_agent：迭代预算、未完成的工具批次接着算。"""
    return run_agent(messages, llm_config, mcp_hub=mcp_hub, cancel=cancel,
                     approvals=approvals, skill_mode_resolver=skill_mode_resolver,
                     resume=resume)


def _run_ready(plan, messages, cfg, client, hub, cancel, approvals, skill_mode_resolver,
               background):
    """跑完"当前就绪的这一批"步骤。返回：
    {iterations, usage, cancelled, problem}——problem 是 (理由, 步骤 id)，None 表示
    这一批全部正常完成。
    """
    by_id = {s["id"]: s for s in plan["steps"]}
    ready = [s for s in plan["steps"] if s["status"] == PENDING
             and all(by_id[d]["status"] == DONE for d in s["depends_on"])]
    ready = ready[:MAX_PARALLEL_STEPS]
    ran = bool(ready)
    if not ready:
        return {"iterations": 0, "usage": {}, "cancelled": False, "problem": None,
                "ran": False}

    # 步骤线程要带着当前线程的日志关联 ID（contextvars 不会自动传给新线程）。
    # 不能把同一个 Context 对象交给多个并行线程跑：一个 Context 同一时刻只能
    # 进入一个线程，第二个线程会直接抛错。所以按值快照，每个线程各写一份。
    log_ids = _log_context_snapshot()
    events: queue.SimpleQueue = queue.SimpleQueue()
    boxes = {}
    threads = []
    for step in ready:
        step["status"] = RUNNING
        box = boxes[step["id"]] = {"token": CancelToken(), "status": None,
                                   "summary": "", "reason": "", "iterations": 0,
                                   "usage": {}, "started": time.perf_counter()}
        logger.info("步骤开始: %s", step["id"],
                    extra={"event": "plan_step_start", "step_id": step["id"]})
        def launch(s=step, b=box, ids=log_ids):
            _restore_log_context(ids)
            _step_worker(s, b, plan, messages, cfg, hub, events,
                         approvals, skill_mode_resolver, background)

        thread = threading.Thread(target=launch, daemon=True, name=f"plan-step-{step['id']}")
        threads.append(thread)
        thread.start()

    result = {"iterations": 0, "usage": {}, "cancelled": False, "problem": None,
              "ran": ran}
    problem_step = None
    live = len(threads)
    while live:
        try:
            item = events.get(timeout=0.5)
        except queue.Empty:
            if _is_cancelled(cancel):
                for box in boxes.values():
                    box["token"].interrupt()
            continue
        if item[0] == "end":
            live -= 1
            continue
        if item[0] == "event":
            _, step_id, event = item
            if event["type"] == "checkpoint":
                boxes[step_id]["iterations"] += 1
                continue
            if result["problem"] is not None or _is_cancelled(cancel):
                continue  # 已经在收摊：同批其余步骤的事件不再外发
            yielded = yield _tag(event, step_id)
            # 某一步报了走不通/要调整：同批其余步骤立刻打断，进入重规划
            if boxes[step_id]["status"] in ("blocked", "replan"):
                for other_id, other in boxes.items():
                    if other_id != step_id:
                        other["token"].interrupt()
    for thread in threads:
        thread.join(timeout=30.0)

    cancelled = _is_cancelled(cancel)
    for step in ready:
        box = boxes[step["id"]]
        step["trace"] = box.get("trace", [])
        result["iterations"] += box["iterations"]
        _add_usage(result["usage"], box["usage"])
        status = box["status"]
        if status is None:
            # 没调 finish_step 就结束了：给了文字回答按完成算，出错/耗尽迭代按走不通
            status = DONE if box["summary"] and not box["reason"] else BLOCKED
        if cancelled and status != DONE:
            step["status"] = PENDING
            result["cancelled"] = True
            continue
        if status == DONE:
            step["status"], step["summary"] = DONE, box["summary"]
            logger.info("步骤完成: %s (%.1fms)", step["id"],
                        (time.perf_counter() - box["started"]) * 1000,
                        extra={"event": "plan_step_done", "step_id": step["id"],
                               "status": DONE})
        else:
            step["status"] = BLOCKED
            if status != "replan":
                step["summary"] = box["summary"]
            logger.warning("步骤 %s 需要重规划（%s）", step["id"], status,
                           extra={"event": "plan_step_done", "step_id": step["id"],
                                  "status": status})
            if problem_step is None:
                problem_step = step
    if result["cancelled"]:
        return result
    if problem_step is not None:
        # 报问题的那一步保持 blocked；同批其余步骤（被顺手打断的、或也报了问题的）
        # 回到待执行，由重规划后的新计划重新安排
        for step in ready:
            if step is not problem_step and step["status"] != DONE:
                step["status"] = PENDING
        result["problem"] = (boxes[problem_step["id"]]["reason"] or "步骤无法完成",
                             problem_step["id"])
    return result


def agent_cancel_token():
    from .react import CancelToken
    return CancelToken()


def _tag(event: dict, step_id: str) -> dict:
    out = dict(event)
    out["step_id"] = step_id
    # 步骤的思考不撤回中栏文字（步骤正文本来就不往中栏流）
    if event["type"] == "thought":
        out["retract"] = False
        out["remaining"] = None
    return out


def _step_worker(step, box, plan, messages, cfg, hub, events, approvals,
                 skill_mode_resolver, background):
    """步骤线程的入口。无论怎么退出都必须发 "end"：调度循环靠数它判断这一批跑完没有，
    漏发一次整个运行就会永久挂起。"""
    try:
        _step_body(step, box, plan, messages, cfg, hub, events, approvals,
                   skill_mode_resolver, background)
    except Exception:
        logger.exception("步骤 %s 执行出错", step["id"])
        box["status"], box["summary"], box["reason"] = "blocked", "", "步骤执行出错，请查看服务端日志"
    finally:
        events.put(("end",))


def _step_body(step, box, plan, messages, cfg, hub, events, approvals,
               skill_mode_resolver, background):
    def finish_step(status: str, summary: str = "", reason: str = "") -> str:
        """本步骤收尾，做完这一步后必须调用。status：done=完成（summary 写做了什么、得到什么结果）；
        blocked=走不通，做不到（reason 写卡在哪）；replan=计划需要调整（reason 写与计划有什么出入，
        或发现了什么更简单的做法）。"""
        box["status"], box["summary"], box["reason"] = status, summary, reason
        return f"步骤已收尾：{status}"

    done_before = [s for s in plan["steps"] if s["status"] == DONE
                   and s["id"] in step["depends_on"]]
    prior = "\n".join(f"- {s['id']} {s['title']}：{s['summary'] or '（无结果）'}"
                      for s in done_before) or "（无）"
    request = plan["goal"]
    step_messages = [{
        "role": "user",
        "content": (
            f"你负责执行一份已确认计划中的一步，步骤标识 {step['id']}。\n\n"
            f"【用户的原始请求】\n{request}\n\n"
            + (f"【之前的对话背景】\n{background}\n\n" if background else "")
            + f"【整份计划】\n{_plan_text(plan)}\n\n"
            f"【你要执行的步骤】\n{step['title']}\n{step['detail']}\n\n"
            f"【前置步骤的结果】\n{prior}\n\n"
            "要求：只做这一步，不要抢做别的步骤；这一步做完、或者发现走不通、"
            "或者发现计划本身有问题时，调用 finish_step 收尾并说明情况。"),
    }]
    trace = box["trace"] = []
    for event in run_agent(step_messages, cfg, mcp_hub=hub, cancel=box["token"],
                           approvals=approvals,
                           skill_mode_resolver=skill_mode_resolver,
                           extra_tools={FINISH_TOOL: (finish_step, {})},
                           terminal_tools={FINISH_TOOL}):
        kind = event["type"]
        if kind == "message":
            continue  # 步骤的上下文不进主对话历史
        if kind == "checkpoint":
            events.put(("event", step["id"], event))
            continue
        if kind in ("tool_start", "tool_result") and event.get("name") == FINISH_TOOL:
            continue
        if kind == "tool_start":
            trace.append({"name": event.get("name"),
                          "args": _clip(event.get("args") or "", _TRACE_ARGS_CHARS),
                          "result": ""})
        elif kind == "tool_result":
            for entry in reversed(trace):
                if entry["result"] == "":
                    entry["result"] = _clip(event.get("result") or "", _TRACE_RESULT_CHARS)
                    break
        elif kind == "text_delta":
            continue  # 步骤正文不往中栏流，最终回答由汇总给出
        elif kind == "done":
            _add_usage(box["usage"], event.get("usage"))
            if box["status"] is None:
                box["summary"] = event.get("content") or ""
                box["reason"] = ""
            continue
        elif kind in ("error", "cancelled"):
            if kind == "error":
                # 耗尽迭代等：按走不通处理，理由用引擎给的那句话
                box["reason"] = event.get("message") or ""
                box["status"] = None
                box["summary"] = ""
            continue
        events.put(("event", step["id"], event))


def _merge_replan(old: list[dict], new: list[dict]) -> list[dict]:
    """用新计划替换剩余工作：完成的步骤保留原记录，被换掉的旧步骤标成跳过。

    步骤"算不算完成"只认执行记录，不认重规划器的话：它把没做过的步骤标成 done
    也不作数，照样要去执行。
    """
    new_ids = {s["id"] for s in new}
    old_by_id = {s["id"]: s for s in old}
    merged = []
    for step in new:
        previous = old_by_id.get(step["id"])
        if previous is not None and previous["status"] == DONE:
            merged.append(previous)  # 已完成的用原记录（带结果摘要与痕迹）
        else:
            step["status"], step["summary"] = PENDING, ""
            merged.append(step)
    for step in old:
        if step["id"] not in new_ids and step["status"] != DONE:
            step["status"] = SKIPPED
            merged.append(step)
    return merged


def _stalled_report(plan: dict, step_id: str, reason: str) -> str:
    done = [f"{s['id']}. {s['title']}：{s['summary'] or '（无结果）'}"
            for s in plan["steps"] if s["status"] == DONE]
    return (f"计划无法继续：步骤 {step_id} {reason}；已达到重规划次数上限（{MAX_REPLANS} 次）。"
            + ("\n已完成的步骤：\n" + "\n".join(done) if done else ""))
