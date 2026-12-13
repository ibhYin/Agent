"""跑评测：逐题驱动 agent，收集事件，按规则判定，落盘报告。

三条设计原则：

1. **只用事件流判定，不看模型内心**。判断依据是"调了哪些工具、顺序如何、
   回答里有什么、文件是否生成"，全部来自 run_agent 的 yield 事件与文件系统。
   这样判定逻辑与模型实现解耦，换模型不影响尺子。

2. **每题一个干净沙箱**。workspace/ 每次清空并铺固定夹具，
   否则上一题写的文件会让下一题"看起来答对了"。

3. **报告永不覆盖**。每次跑都写新文件，带上时间戳与配置指纹；
   覆盖一次就丢一次基线，比较就失去意义（这条是 askdb 项目踩过的坑）。
"""
import json
import re
import shutil
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from agent_engine import config
from agent_engine.graph.react import run_agent
from agent_engine.tools.registry import WORKSPACE
from . import dataset

REPORTS_DIR = Path(__file__).resolve().parent / "reports"

# 每题的固定夹具：文件名与内容都写死，评测才能复现。
# notes.txt 里的 42 是 t17 的输入（42*2=84），写清楚便于对照。
FIXTURES = {
    "notes.txt": "GlassBox benchmark fixture. The answer number is 42.\n",
}


@dataclass
class TaskResult:
    """一道题的运行结果。"""

    id: str
    prompt: str
    difficulty: int
    category: str
    # 是否通过
    passed: bool
    # 判定细节：哪一条没过，为什么
    reasons: list[str] = field(default_factory=list)
    # agent 实际调用的工具名（按调用顺序）
    tools_called: list[str] = field(default_factory=list)
    # 最终回答
    answer: str = ""
    # 生成的相对路径文件
    files_created: list[str] = field(default_factory=list)
    # 耗时（秒）
    duration: float = 0.0
    # token 用量（累加所有轮次）
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    # 迭代轮次（模型调用了几次）
    steps: int = 0
    # 是否出现 error 事件
    error: str = ""


def _reset_workspace() -> None:
    """清空并重建沙箱，铺上固定夹具。"""
    if WORKSPACE.exists():
        shutil.rmtree(WORKSPACE)
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    for name, content in FIXTURES.items():
        (WORKSPACE / name).write_text(content, encoding="utf-8")


def _snapshot() -> set[str]:
    """当前 workspace 里的文件集合（相对路径）。"""
    if not WORKSPACE.exists():
        return set()
    return {str(p.relative_to(WORKSPACE)) for p in WORKSPACE.rglob("*") if p.is_file()}


# 抽出一个完整的数字 token：允许 "28.0" 这种小数，"42." 这种句末句号
# 不算小数部分（点后面没有数字），所以 "42." 抽出 42。
_NUMBER = re.compile(r"(?<![\d.])\d+(?:[.]\d+)*")

# 行首的列表序号（"1. "、"2) "、"3、"，markdown 与纯文本都算）。
# 这是排版不是内容：模型答"我做不到"后面跟一串建议时，序号会被当成答案。
_LIST_MARKER = re.compile(r"^[ \t]*\d+[.)、][ \t]+", re.M)


def _contains(answer: str, needle: str) -> bool:
    """回答里是否真的给出了这个片段（不区分大小写）。

    数字片段按**数值**比较，不按字符子串比较。原因有三条：

    - 字符子串会让 "42" 命中 "142"，把算错的答案判成对的；
    - 反过来，子串又会把 "28" 判成没出现，而模型答的是 "28.0"——同一个值；
    - 行首的 "1. " 是列表序号，不是它给出的答案（h06 就是这么假绿的）。

    所以先剥列表序号，再抽出完整数字 token 比浮点值。非数字片段仍走子串：
    中文没有词边界，硬加边界会把正确答案判错。
    """
    answer = answer or ""
    if not needle:
        return True
    if re.fullmatch(r"\d+(?:\.\d+)?", needle):
        want = float(needle)
        body = _LIST_MARKER.sub("", answer)
        return any(float(n) == want for n in _NUMBER.findall(body))
    return needle.lower() in answer.lower()


def _judge(task: dataset.Task, *, tools: list[str], answer: str,
           new_files: set[str], error: str) -> tuple[bool, list[str]]:
    """按任务定义判定是否通过，返回 (passed, 失败原因列表)。

    每个条件都单独记录失败原因——只报"没过"没法改进。
    """
    reasons: list[str] = []

    if error:
        reasons.append(f"运行出错：{error}")

    # 1. 必须调用却漏掉的工具
    if task.expect_tools:
        if task.ordered:
            # 顺序敏感：期望序列必须是实际序列的子序列（允许中间有别的工具）
            it = iter(tools)
            missing = [t for t in task.expect_tools if not any(t == x for x in it)]
            if missing:
                reasons.append(
                    f"工具调用顺序不符：期望按序 {task.expect_tools}，实际 {tools}")
        else:
            missing = [t for t in task.expect_tools if t not in tools]
            if missing:
                reasons.append(f"漏调工具：{missing}（实际调用 {tools}）")

    # 2. 不该调用却调了的工具
    if task.forbid_tools:
        bad = [t for t in tools if t in task.forbid_tools]
        if bad:
            reasons.append(f"不该调用：{bad}（纯对话/自足任务）")

    # 3. 回答里必须出现的片段
    # 纯数字片段按词边界匹配：h06 期望 "1"，而模型答"我无法统计"后列了个
    # "1. 你把文件名贴给我"，子串匹配会把这个序号当成答案，判成通过。
    # 这种假绿比判错更危险——它让一个明确失败的行为看起来是对的。
    if task.expect_answer:
        missing = [s for s in task.expect_answer if not _contains(answer, s)]
        if missing:
            reasons.append(f"回答缺少关键内容：{missing}")

    # 3b. 至少命中一个即可（表达同一种语义的多种说法）
    if task.expect_any:
        if not any(_contains(answer, s) for s in task.expect_any):
            reasons.append(
                f"回答未命中任一预期表达：{task.expect_any}")

    # 3c. 正则形状断言（用于内容由模型现场生成、无法预设字面值的题）
    if task.expect_regex:
        if not re.search(task.expect_regex, answer or ""):
            reasons.append(f"回答不匹配形状 {task.expect_regex}")

    # 4. 必须生成的文件
    if task.expect_files:
        missing = [f for f in task.expect_files if f not in new_files]
        if missing:
            reasons.append(f"未生成文件：{missing}")

    return (not reasons), reasons


def run_task(task: dataset.Task, llm_config: dict | None = None,
             mcp_hub_factory=None) -> TaskResult:
    """跑一道题。多轮任务会把 turns 逐轮发进**同一段历史**。"""
    _reset_workspace()
    before = _snapshot()

    tools: list[str] = []
    answer = ""
    error = ""
    steps = 0
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    # 多轮共用这一份历史：第二轮能看到第一轮说过什么，这才是"多轮"
    messages: list[dict] = []
    prompts = task.turns or [task.prompt]

    hub = mcp_hub_factory() if mcp_hub_factory else None
    started = time.time()
    try:
        for prompt in prompts:
            messages.append({"role": "user", "content": prompt})
            turn_answer = ""
            for event in run_agent(messages, llm_config, mcp_hub=hub):
                kind = event.get("type")
                if kind == "tool_start":
                    tools.append(event.get("name", ""))
                elif kind == "done":
                    turn_answer = event.get("content") or ""
                    turn_usage = event.get("usage") or {}
                    for key in usage:
                        usage[key] = usage[key] + (turn_usage.get(key) or 0)
                    steps += 1
                elif kind == "error":
                    error = event.get("message", "")
                    break
                elif kind == "message":
                    msg = event.get("message") or {}
                    # 把这一轮的消息接进历史，下一轮才能延续上下文
                    messages.append(msg)
                    if msg.get("role") == "assistant":
                        steps += 1
            if error:
                break
            # 本轮最终回答必须接回历史，否则下一轮模型看不到自己刚说过什么：
            # 多轮题会退化成"连续几个互不相干的问题"，而分数照样可能很高
            # （模型照样能编出一个 4 位数字通过正则断言）。这是评测里最隐蔽
            # 的一种假绿——宁可多存一条消息，也不能让多轮变成假多轮。
            if turn_answer:
                messages.append({"role": "assistant", "content": turn_answer})
            # 最终回答取**最后一轮**的
            answer = turn_answer
    finally:
        if hub is not None:
            try:
                hub.close()
            except Exception:
                pass
    duration = time.time() - started

    after = _snapshot()
    new_files = after - before
    passed, reasons = _judge(task, tools=tools, answer=answer,
                             new_files=new_files, error=error)

    return TaskResult(
        id=task.id, prompt=task.prompt, difficulty=task.difficulty,
        category=task.category, passed=passed, reasons=reasons,
        tools_called=tools, answer=answer, files_created=sorted(new_files),
        duration=round(duration, 3),
        prompt_tokens=usage.get("prompt_tokens", 0),
        completion_tokens=usage.get("completion_tokens", 0),
        total_tokens=usage.get("total_tokens", 0),
        steps=steps, error=error,
    )


def _percentile(values: list[float], p: float) -> float:
    """线性插值分位数。空列表返回 0，避免除零。"""
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def summarize(results: list[TaskResult]) -> dict:
    """汇总指标。分档、分类都给——单一总分看不出问题在哪。"""
    total = len(results)
    passed = [r for r in results if r.passed]
    durations = [r.duration for r in results]
    tokens = [r.total_tokens for r in results if r.total_tokens]
    steps = [r.steps for r in results if r.steps]

    by_difficulty: dict[str, dict] = {}
    for d in dataset.DIFFICULTIES:
        subset = [r for r in results if r.difficulty == d]
        if subset:
            ok = sum(1 for r in subset if r.passed)
            by_difficulty[str(d)] = {
                "total": len(subset), "passed": ok,
                "rate": round(ok / len(subset), 4),
            }

    by_category: dict[str, dict] = {}
    for cat in sorted({r.category for r in results}):
        subset = [r for r in results if r.category == cat]
        ok = sum(1 for r in subset if r.passed)
        by_category[cat] = {
            "total": len(subset), "passed": ok,
            "rate": round(ok / len(subset), 4),
        }

    return {
        "total": total,
        "passed": len(passed),
        # 主指标：任务通过率
        "accuracy": round(len(passed) / total, 4) if total else 0.0,
        "by_difficulty": by_difficulty,
        "by_category": by_category,
        "avg_steps": round(sum(steps) / len(steps), 2) if steps else 0.0,
        "avg_tokens": round(sum(tokens) / len(tokens), 1) if tokens else 0.0,
        "p50_seconds": round(_percentile(durations, 0.50), 3),
        "p95_seconds": round(_percentile(durations, 0.95), 3),
        "total_seconds": round(sum(durations), 1),
    }


def run_all(tasks: list[dataset.Task] | None = None,
            llm_config: dict | None = None,
            mcp_hub_factory=None,
            limit: int | None = None,
            only: list[str] | None = None) -> dict:
    """跑全套并返回报告 dict（不落盘，落盘交给 save_report）。"""
    tasks = tasks or dataset.load()
    if only:
        wanted = set(only)
        tasks = [t for t in tasks if t.id in wanted]
    if limit:
        tasks = tasks[:limit]

    cfg = config.get_config(llm_config)
    results: list[TaskResult] = []
    for i, task in enumerate(tasks, 1):
        print(f"[{i}/{len(tasks)}] {task.id} ({task.category}, d{task.difficulty}) "
              f"{task.prompt[:36]}", flush=True)
        r = run_task(task, llm_config=llm_config, mcp_hub_factory=mcp_hub_factory)
        mark = "PASS" if r.passed else "FAIL"
        print(f"        {mark}  {r.duration:.1f}s  "
              f"{r.steps} steps  {r.total_tokens} tokens", flush=True)
        if not r.passed:
            for reason in r.reasons:
                print(f"        - {reason}", flush=True)
        results.append(r)

    report = {
        "schema": 1,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "model": cfg.get("model") or "(未配置)",
        "base_url": cfg.get("base_url") or "",
        "summary": summarize(results),
        "results": [asdict(r) for r in results],
    }
    return report


def save_report(report: dict, directory: Path | None = None) -> Path:
    """落盘，文件名带时间戳，**永不覆盖**已有报告。"""
    directory = directory or REPORTS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    model = "".join(c if c.isalnum() or c in "-_" else "_"
                    for c in str(report.get("model", "unknown")))[:32]
    path = directory / f"{stamp}-{model}.json"
    # 理论上时间戳已唯一，但同一秒跑两次时加序号，绝不做覆盖
    n = 1
    while path.exists():
        path = directory / f"{stamp}-{model}-{n}.json"
        n += 1
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
