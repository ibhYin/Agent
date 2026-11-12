"""评测集：一组带"标准答案"的任务，用来给 agent 打分。

每题要能**机器判定**，所以答案形式分三类：

1. `expect_tools`：必须调用哪些工具（顺序敏感由 `ordered` 控制）。
   判断"选对工具"是 agent 与聊天机器人的分界线。
2. `expect_answer`：最终回答里必须出现的片段（全部命中才算对）。
   用来判断"结果对不对"，而不只是"调没调"。
3. `expect_files`：任务结束时工作区里应该出现哪些文件（多步写文件任务）。

三者可以组合。判定逻辑在 runner.py，这里只放数据与加载。

设计上刻意把题分成几个难度档（difficulty 1-3），因为单一总分看不出问题在哪：
1 档是单工具直达，2 档要多步或参数推理，3 档要跨工具串联并且容易选错工具。
"""
import json
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parent.parent.parent / "eval" / "tasks.json"


@dataclass
class Task:
    """一道评测题。"""

    id: str
    prompt: str
    # 多轮任务：依次发给 agent 的若干句话。非空时 prompt 只用于显示，
    # 实际对话按 turns 逐轮进行，且**共用同一段历史**（这才是多轮）。
    # 判定只看最后一轮结束后的状态。
    turns: list[str] = field(default_factory=list)
    # 必须调用的工具名（顺序不敏感，除非 ordered=True）
    expect_tools: list[str] = field(default_factory=list)
    # 是否要求调用顺序与 expect_tools 完全一致
    ordered: bool = False
    # 不允许调用的工具（用来抓"该不动手时乱动手"）
    forbid_tools: list[str] = field(default_factory=list)
    # 最终回答里必须出现的片段（不区分大小写）
    expect_answer: list[str] = field(default_factory=list)
    # 回答里**至少出现一个**即可的片段。用于表达"承认做不到"这类语义，
    # 因为模型可能说"无法/没法/不能"，写死一个词会把正确答案判错。
    expect_any: list[str] = field(default_factory=list)
    # 回答必须匹配的正则。用于"内容是模型现场生成的、无法预设字面值"的题，
    # 比如让它编一个暗号再复述——只能断言形状（4 位数字），不能断言具体值。
    expect_regex: str = ""
    # 结束后工作区里应当存在的文件（相对 workspace/）
    expect_files: list[str] = field(default_factory=list)
    # 难度档：1 单工具 / 2 多步或参数推理 / 3 跨工具串联 / 4 陷阱与长链
    difficulty: int = 1
    # 分类标签，用于失败归因
    category: str = "general"
    # 说明这道题想考什么（给报告和错题本用）
    note: str = ""


# 合法难度档。4 档专放"看起来简单、实际容易翻车"的题：
# 否定指令、条件分支、大数精度、能力不足时是否诚实。
DIFFICULTIES = (1, 2, 3, 4)


def load(path: Path | None = None) -> list[Task]:
    """读评测集。文件不存在就报错——没有题跑不出分数，不能静默返回空。"""
    path = path or DEFAULT_PATH
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    tasks = []
    for item in raw["tasks"]:
        tasks.append(Task(**item))
    return tasks


def validate(tasks: list[Task]) -> list[str]:
    """体检评测集：题目本身有问题时，跑出来的分数全是噪音。

    返回问题列表（空列表表示没问题）。这里的检查都是"不看模型也能判"的：
    id 唯一、题面非空、至少有一个判定条件。
    """
    problems: list[str] = []
    seen: set[str] = set()
    for t in tasks:
        if not t.id:
            problems.append("存在没有 id 的题目")
            continue
        if t.id in seen:
            problems.append(f"{t.id}: id 重复")
        seen.add(t.id)
        if not t.prompt.strip() and not t.turns:
            problems.append(f"{t.id}: 题面为空（prompt 与 turns 都没有）")
        if t.turns and len(t.turns) < 2:
            problems.append(f"{t.id}: turns 至少要有 2 轮才算多轮")
        if not (t.expect_tools or t.expect_answer or t.expect_files
                or t.expect_any or t.expect_regex):
            problems.append(f"{t.id}: 没有任何判定条件，永远算对")
        if t.ordered and not t.expect_tools:
            problems.append(f"{t.id}: ordered=True 但没有 expect_tools")
        if t.difficulty not in DIFFICULTIES:
            problems.append(f"{t.id}: difficulty 必须是 {'/'.join(map(str, DIFFICULTIES))}")
        overlap = set(t.expect_tools) & set(t.forbid_tools)
        if overlap:
            problems.append(f"{t.id}: 工具 {overlap} 同时出现在 expect 与 forbid")
    return problems
