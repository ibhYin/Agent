"""断点续跑的检查点数据结构。

run_agent 是无状态的：吃一个 messages 列表，产出事件流。已完成的消息
由宿主实时落库（chat 与 A2A 共用 ChatMessage 表），所以"恢复对话内容"
宿主侧已经有了。这里只补消息表达不了的三样东西：

- iteration：迭代游标。MAX_ITERATIONS 是一次运行的总预算，不持久化的
  话恢复后会从第 1 轮重新数，预算凭空多出一截。
- usage：累计 token。恢复后继续累加，成本统计不重不漏。
- awaiting：暂停在审批/输入上的那次工具调用。恢复时按宿主给的决策
  （批准 / 拒绝 / 还没决定）走对应分支。

半截流式文本故意不进检查点：那一轮还没执行任何工具（无副作用），
恢复时作废重跑本轮 LLM 调用即可——OpenAI 格式没法从半截 assistant
消息续生成，硬存只会误导恢复逻辑。同理，"未完成工具批次"也不进
检查点：最后一条 assistant 消息的 tool_calls 里哪些还没结果，从落库
消息里就能推导出来，存一份反而要维护两处的一致性。

本模块保持纯 Python（不依赖 Django），引擎与宿主共用同一套校验。
"""
from dataclasses import dataclass, field

# checkpoint 结构版本。宿主落库时带上；恢复时版本对不上就当没有检查点
# （整轮重跑），宁可重做也不能拿旧结构乱解释。
CHECKPOINT_VERSION = 2
# 仍可恢复的旧版本。v1 = 没有计划字段（规划模式加入之前的检查点），按"无计划"还原
COMPATIBLE_VERSIONS = (1, CHECKPOINT_VERSION)


@dataclass
class ResumePoint:
    """run_agent(resume=...) 的恢复入参。

    宿主从落库的 checkpoint dict 还原（from_dict），引擎据此接着跑：
    循环从 iteration 开始、usage 继续累加、awaiting 的工具按 decision 处理。
    """

    # 从第几轮继续（1-based）。已完成轮数 = iteration - 1；
    # 恢复的第一轮要么是"补完工具批次"，要么是"半截文本作废重跑"。
    iteration: int = 1
    # 上次运行累计的 token 用量（prompt/completion/total/cached_tokens）
    usage: dict = field(default_factory=dict)
    # 挂起的审批：{"tool_call": {"id","name","arguments"}, "source": "local"|"mcp",
    #  "decision": True|False|None}。decision 由宿主在恢复前填入；
    # None 表示还没决策（chat 恢复时重新走审批弹窗）。
    awaiting: dict | None = None
    # 规划模式的计划状态（见 agent_engine/graph/planner.py::PlanState.to_dict）。
    # None = 普通循环的运行，或旧版检查点。
    plan: dict | None = None

    def to_dict(self) -> dict:
        return {
            "v": CHECKPOINT_VERSION,
            "iteration": self.iteration,
            "usage": dict(self.usage),
            "awaiting": dict(self.awaiting) if self.awaiting else None,
            "plan": dict(self.plan) if self.plan else None,
        }

    @classmethod
    def from_dict(cls, data) -> "ResumePoint | None":
        """宿主落库的 checkpoint dict -> ResumePoint；空/不合法返回 None。

        返回 None 时调用方按全新运行处理——这正是"没有检查点"的语义，
        断点续跑只应该在数据完整可信时生效。
        """
        # 版本只认兼容清单里的：太新（别的版本写的）或太旧都不猜，按没有检查点处理
        if not isinstance(data, dict) or data.get("v") not in COMPATIBLE_VERSIONS:
            return None
        iteration = data.get("iteration")
        if not isinstance(iteration, int) or iteration < 1:
            return None
        usage = data.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        awaiting = data.get("awaiting")
        if awaiting is not None:
            if not isinstance(awaiting, dict) or not isinstance(
                    awaiting.get("tool_call"), dict):
                awaiting = None
            else:
                # decision 只认三态；其他值一律当"还没决定"（默认不执行）
                if awaiting.get("decision") not in (True, False, None):
                    awaiting["decision"] = None
        plan = data.get("plan")
        if not isinstance(plan, dict):
            plan = None
        return cls(iteration=iteration, usage=usage, awaiting=awaiting, plan=plan)


def make_checkpoint(iteration: int, usage: dict,
                    awaiting: dict | None = None, plan: dict | None = None) -> dict:
    """引擎在检查点边界构造的落库 dict（也是 checkpoint 事件的载荷）。"""
    return {
        "v": CHECKPOINT_VERSION,
        "iteration": int(iteration),
        "usage": dict(usage),
        "awaiting": awaiting,
        "plan": plan,
    }
