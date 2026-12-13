"""工具调用确认协调器：host-mediated consent 的落地。

MCP 的安全模型是"宿主中介"：模型想用有副作用的工具时，宿主先把请求拿给
用户看，用户同意才执行。这个模块就是那条"拿给用户看"的通道——
`run_agent` 在执行需确认的工具前调 `request()` 阻塞等待，
/chat/approve 端点调 `resolve()` 放行或拒绝。

为什么不用全局单例：一次确认只属于一次聊天流。按 token 建实例、
chat_stream 闭包持有它、approve 端点按 token 查回来，边界清晰，
测试里也能干净地建、用、拆。
"""
import secrets
import threading
import time


class ToolApproval:
    """一次待确认的工具调用。"""

    def __init__(self, token: str, tool_name: str, arguments: str, source: str):
        self.token = token
        self.tool_name = tool_name
        self.arguments = arguments      # 原始 JSON 字符串，展示用
        self.source = source            # "local" | "mcp"
        # None=还在等；True=批准；False=拒绝
        self.decision: bool | None = None
        # 流结束（断开/取消）时由 discard() 置位：等待者醒来走拒绝路径，
        # 不能再傻等一个永远不会来的决策
        self.aborted = False


class ApprovalCoordinator:
    """管理一次聊天流内的所有待确认工具调用。

    对外两个同步方法：`request()`（agent 工作线程调用，阻塞等结果）
    和 `resolve()`（HTTP 请求线程调用，立即返回）。内部用 Condition
    做跨线程唤醒，pending 表加锁保护。
    """

    def __init__(self, timeout: float = 120.0):
        self.timeout = timeout
        self._cond = threading.Condition()
        self._pending: dict[str, ToolApproval] = {}

    def begin(self, tool_name: str, arguments: str, source: str) -> ToolApproval:
        """登记一次待确认调用，立刻返回（带 token）。

        拆成 begin/wait 两步而不是一个阻塞的 request()：agent 要先把
        token 发给前端（approval_required 事件），前端才能凭 token
        调 /chat/approve。如果 token 在阻塞等待的内部才生成，
        就永远到不了前端手里。
        """
        approval = ToolApproval(
            token=secrets.token_urlsafe(16),
            tool_name=tool_name,
            arguments=arguments,
            source=source,
        )
        with self._cond:
            self._pending[approval.token] = approval
        return approval

    def wait(self, approval: ToolApproval) -> ToolApproval:
        """阻塞等待上面登记的那次调用被决策。

        必须先在锁内检查 decision 再等待：决策可能已经发生（resolve 在
        wait 之前被调到），无条件 cond.wait 会错过那次唤醒，白白挂到超时。
        循环 + 截止时间兼顾虚假唤醒与超时。

        超时按拒绝处理：一个没人理的确认请求不该让 agent 永远挂住。
        超时后把请求从表里摘掉，迟到的决策落不到没人等的 token 上。
        """
        deadline = time.monotonic() + self.timeout
        with self._cond:
            while approval.decision is None and not approval.aborted:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            if approval.decision is None:
                self._pending.pop(approval.token, None)
        # decision 为 None（超时/流中止）同样按拒绝算
        return approval

    def peek(self, token: str) -> ToolApproval | None:
        """只读查看一次待确认调用（approve 端点打日志用），不改变任何状态。"""
        with self._cond:
            return self._pending.get(token)

    def resolve(self, token: str, approved: bool) -> bool:
        """写入决策并唤醒等待者。token 不存在（已处理/已超时）返回 False。"""
        with self._cond:
            approval = self._pending.pop(token, None)
            if approval is None:
                return False
            approval.decision = approved
            self._cond.notify_all()
            return True

    def discard(self) -> None:
        """流结束时清空所有还没处理的请求，别让它们挂在表里。"""
        with self._cond:
            for approval in self._pending.values():
                approval.aborted = True
            self._pending.clear()
            self._cond.notify_all()
