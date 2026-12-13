"""A2A 任务执行器：把 run_agent 的事件流映射成 Task 的状态与产物。

并发模型说明（这是本文件最需要注意的地方）：
`run_agent` 是同步生成器，一次任务可能要跑十几秒。若在请求线程里直接跑，
`message/send` 与 `tasks/get` 会互相阻塞（尤其 Django 的 dev server 是多线程，
但客户端可能只开一条连接）。

所以这里给每个任务起一个**后台线程**跑 run_agent，主线程只负责：
- 建 Task、写入内存存储
- 轮询/等待状态变化
- 把事件写进任务的 history 与 artifacts

`tasks/cancel` 只置标记（Event），由 run_agent 在最近的边界退出：退避等待
立刻醒来、正在接收的流被关闭、后续工具不再执行（正在跑的工具不强杀）。
"""
import logging
import threading
import time
from collections import OrderedDict

import agent_engine.a2a.protocol as proto
from agent_engine.graph.react import run_agent

logger = logging.getLogger(__name__)

MAX_TASKS = 200          # 内存里最多保留多少个任务
TASK_TTL_SECONDS = 6 * 3600

# 任务状态：协议枚举 <-> 持久化行的内部枚举（chat.models.AgentRun.state）。
# AgentRun 对两种运行（chat / a2a）用同一套词表，所以协议状态要映射过去。
# interrupted 没有协议对应物——它是宿主清扫给"进程被杀"的任务打的标记，
# 协议面上按 INPUT_REQUIRED 输出（语义一致：等客户端发消息继续）。
STATE_TO_ROW = {
    proto.SUBMITTED: "running",
    proto.WORKING: "running",
    proto.COMPLETED: "completed",
    proto.FAILED: "failed",
    proto.CANCELED: "canceled",
    proto.INPUT_REQUIRED: "awaiting_input",
    proto.AUTH_REQUIRED: "awaiting_input",
}
ROW_TO_STATE = {
    "running": proto.WORKING,
    "completed": proto.COMPLETED,
    "failed": proto.FAILED,
    "canceled": proto.CANCELED,
    "awaiting_input": proto.INPUT_REQUIRED,
    "interrupted": proto.INPUT_REQUIRED,
}


class TaskStore:
    """内存任务存储 + 可选的数据库写穿（断点续跑的持久化底座）。

    之前只有内存 OrderedDict、重启即丢，旧 docstring 写过"真正需要跨重启
    的话，应该把 Task 落到数据库"——现在由宿主注入两个回调实现，本类
    保持不依赖 Django，落库细节全在宿主（chat/a2a_views）：

    - persist(snapshot)：create 和每次 save(task) 时在**调用线程**同步执行，
      把任务快照写进宿主的存储。A2A 执行线程里写 sqlite 必须自带写锁
      重试与关连接（见 chat/a2a_views._persist_task_run 的注释）。
    - load_all()：返回持久化的快照列表。get/list 内存未命中时懒水合一次，
      跨重启仍能查到旧任务（重启前被打断的状态由宿主清扫改写）。
    """

    def __init__(self, max_tasks: int = MAX_TASKS,
                 persist=None, load_all=None):
        self._tasks: OrderedDict[str, proto.A2ATask] = OrderedDict()
        self._lock = threading.RLock()
        self._max_tasks = max_tasks
        self._persist = persist
        self._load_all = load_all
        # 没有水合回调就永远视作已水合（纯内存用法，行为与从前一致）
        self._hydrated = load_all is None

    def create(self, context_id: str, message: dict) -> proto.A2ATask:
        task = proto.A2ATask(
            task_id=proto.new_id("task"),
            context_id=context_id,
            history=[message],
        )
        with self._lock:
            self._tasks[task.task_id] = task
            self._evict()
        self.save(task)
        return task

    def save(self, task: proto.A2ATask) -> None:
        """任务变更后的显式落库点：状态 / history / artifacts / checkpoint 动过就调。

        写穿失败只记日志不抛：落库不该弄挂执行中的任务，代价是最多丢一次
        进度——重启后按上一个检查点恢复。
        """
        with self._lock:
            self._tasks[task.task_id] = task
        if self._persist is not None:
            try:
                self._persist(self.snapshot(task))
            except Exception:
                logger.exception("任务 %s 落库失败", task.task_id)

    def snapshot(self, task: proto.A2ATask) -> dict:
        """持久化形状（A2ATask.from_dict 的输入）。

        字段值是引用不是深拷贝：persist 回调应立即序列化落库，不要长期持有。
        """
        return {
            "task_id": task.task_id,
            "context_id": task.context_id,
            "state": STATE_TO_ROW.get(task.state, "running"),
            "status_message": task.status_message,
            "artifacts": task.artifacts,
            "history": task.history,
            "error": task.error,
            "checkpoint": task.checkpoint,
            "created_at": task.created_at,
            "updated_at": task.updated_at,
            "status_timestamp": task.status_timestamp,
        }

    def _hydrate_all(self) -> None:
        """把宿主存储里的任务快照读回来（懒执行一次）。

        持久化行的内部状态映射回协议状态；"interrupted"（宿主清扫给
        进程被杀任务打的标记）且没带状态说明的，补一条客户端能读懂的。
        """
        if self._hydrated:
            return
        self._hydrated = True
        try:
            snapshots = self._load_all() or []
        except Exception:
            logger.exception("读取持久化任务失败，按空表继续")
            return
        for snap in snapshots:
            task_id = snap.get("task_id")
            if not task_id or task_id in self._tasks:
                continue
            data = dict(snap)
            internal = data.get("state") or "running"
            data["state"] = ROW_TO_STATE.get(internal, proto.WORKING)
            if internal == "interrupted" and not data.get("status_message"):
                data["status_message"] = proto.agent_message(
                    "任务因服务重启中断；发送消息即可从断点继续"
                    "（已完成的工具不会重复执行）。",
                    task_id=task_id, context_id=data.get("context_id") or "")
            self._tasks[task_id] = proto.A2ATask.from_dict(data)

    def get(self, task_id: str) -> proto.A2ATask | None:
        with self._lock:
            self._hydrate_all()
            return self._tasks.get(task_id)

    def list(self, context_id: str | None = None) -> list[proto.A2ATask]:
        with self._lock:
            self._hydrate_all()
            tasks = list(self._tasks.values())
        if context_id:
            tasks = [t for t in tasks if t.context_id == context_id]
        return sorted(tasks, key=lambda t: t.updated_at, reverse=True)

    def _evict(self) -> None:
        """优先淘汰已终结且最久未更新的任务，避免内存无限增长。"""
        if len(self._tasks) <= self._max_tasks:
            return
        now = time.time()
        for task_id in list(self._tasks):
            task = self._tasks[task_id]
            expired = (now - task.updated_at) > TASK_TTL_SECONDS
            if expired and task.terminal:
                del self._tasks[task_id]
        while len(self._tasks) > self._max_tasks:
            oldest = next(iter(self._tasks))
            del self._tasks[oldest]

    def clear(self) -> None:
        with self._lock:
            self._tasks.clear()
            # 水合标记一并重置：宿主（主要是测试）可能清掉内存又清了库，
            # 之后的 get/list 要能重新从持久层读回来
            self._hydrated = self._load_all is None


class TaskRunner:
    """在后台线程里跑 run_agent，把事件写进 Task。

    on_persist：可选回调，用来把对话写进 ChatSession（复用聊天历史）。

    断点续跑：任务暂停（paused 事件 → INPUT_REQUIRED）或进程重启后，
    宿主从落库的检查点还原恢复点，用 start_resume 接着跑。已落库的消息
    由宿主重建成 history 传入，引擎只补跑没有结果的那几个工具。
    """

    def __init__(self, store: TaskStore, llm_config: dict | None = None,
                 mcp_hub_factory=None, on_persist=None, log_context_setup=None):
        self.store = store
        self.llm_config = llm_config
        self._mcp_hub_factory = mcp_hub_factory
        self._on_persist = on_persist
        # 宿主注入的日志上下文回调（签名 f(task)，在执行线程里、任务开始前
        # 调用）：把 task_id/context_id 写进宿主的日志关联体系。引擎不 import
        # 宿主的日志模块，只回调——保持 agent_engine 不依赖任何项目包。
        self._log_context_setup = log_context_setup
        self._threads: dict[str, threading.Thread] = {}
        self._lock = threading.RLock()

    # ---------- 启动 ----------

    def start(self, task: proto.A2ATask, user_text: str, history: list[dict] | None = None,
              mcp_specs: list | None = None) -> threading.Thread:
        """起后台线程跑任务。

        mcp_specs 要在**调用线程**里读好再传进来：MCP 配置存在数据库里，
        而 sqlite 在另一个线程里读会撞上写锁（表现为 database table is locked）。
        建连（spawn 子进程）仍然放在后台线程做，那才是慢的部分。
        """
        thread = threading.Thread(
            target=self._run, args=(task, user_text, history or [], mcp_specs),
            daemon=True, name=f"a2a-{task.task_id}",
        )
        with self._lock:
            self._threads[task.task_id] = thread
        thread.start()
        return thread

    def start_resume(self, task: proto.A2ATask, resume: dict, history: list[dict] | None = None,
                     extra_user_message: dict | None = None,
                     mcp_specs: list | None = None) -> threading.Thread:
        """从落库的检查点恢复任务（重启续跑 / INPUT_REQUIRED 决策后续跑）。

        resume 是 A2ATask.checkpoint（checkpoint.make_checkpoint 的形状）；
        history 是宿主从落库消息重建的历史；审批决策已在
        resume["awaiting"]["decision"] 里，新指令走 extra_user_message。
        """
        thread = threading.Thread(
            target=self._run, args=(task, None, history or [], mcp_specs),
            kwargs={"resume": resume, "extra_user_message": extra_user_message},
            daemon=True, name=f"a2a-resume-{task.task_id}",
        )
        with self._lock:
            self._threads[task.task_id] = thread
        thread.start()
        return thread

    # ---------- 执行 ----------

    def _run(self, task: proto.A2ATask, user_text: str | None, history: list[dict],
             mcp_specs: list | None = None,
             resume: dict | None = None,
             extra_user_message: dict | None = None) -> None:
        if self._log_context_setup is not None:
            try:
                self._log_context_setup(task)
            except Exception:
                # 日志上下文绝不能影响任务执行；宿主自己的日志体系会暴露问题
                logger.warning("日志上下文设置失败（task=%s）", task.task_id,
                               exc_info=True)
        hub = None
        try:
            task.set_state(proto.WORKING)
            if resume is not None:
                # 恢复点先落到任务上：这次再挂，下次还能按同一处恢复
                task.checkpoint = dict(resume)
            self.store.save(task)

            messages = list(history)
            if user_text:
                # 新任务的首条用户消息：进历史并落库。续写的新指令不走这里——
                # 它必须等未完成的工具批次补完之后才能进历史（tool_calls 与
                # 结果之间不能夹 user 消息，否则下一轮请求 400），由引擎在
                # 正确时机 append 并以 message 事件交回来落库。
                messages.append({"role": "user", "content": user_text})
                self._persist({"role": "user", "content": user_text})

            if self._mcp_hub_factory is not None:
                hub = (self._mcp_hub_factory(mcp_specs) if mcp_specs is not None
                       else self._mcp_hub_factory())

            answer_parts: list[str] = []
            for event in run_agent(messages, self.llm_config, mcp_hub=hub,
                                   cancel=task.cancel_event,
                                   resume=resume,
                                   pause_on_approval=True,
                                   extra_user_message=extra_user_message):
                kind = event.get("type")
                if kind == "cancelled":
                    # HTTP 的 CancelTask 已先把状态写成 canceled；这里是兜底，
                    # 覆盖"只置标记没改状态"的调用方
                    if not task.terminal:
                        task.set_state(proto.CANCELED, proto.agent_message(
                            "任务已按请求取消。", task_id=task.task_id,
                            context_id=task.context_id))
                    self.store.save(task)
                    return
                if kind == "text_delta":
                    answer_parts.append(event.get("content", ""))
                elif kind == "checkpoint":
                    # 检查点：轮次预算 / token 累计 / 挂起审批——断点续跑的游标
                    task.checkpoint = {k: v for k, v in event.items() if k != "type"}
                    self.store.save(task)
                elif kind == "paused":
                    # 需确认的工具在等决策：INPUT_REQUIRED。客户端带 taskId 发
                    # 消息续跑——data part 做决策，或发新指令（拒绝该工具并继续）
                    task.checkpoint = {k: v for k, v in event.items() if k != "type"}
                    pending = (task.checkpoint.get("awaiting") or {}).get("tool_call") or {}
                    task.set_state(proto.INPUT_REQUIRED, proto.agent_message(
                        f"任务暂停：工具 {pending.get('name')} 等待确认。发送消息继续："
                        'data part 传 {"approved": true/false} 做决策，'
                        "或直接发新指令（将拒绝该工具并继续）。",
                        task_id=task.task_id, context_id=task.context_id))
                    self.store.save(task)
                    return
                elif kind == "tool_start":
                    # 工具调用也进 history，客户端能看见 agent 在做什么
                    task.history.append(proto.agent_message(
                        f"调用工具 {event.get('name')}（{event.get('source', 'local')}）",
                        task_id=task.task_id, context_id=task.context_id))
                    task.updated_at = time.time()
                    self.store.save(task)
                elif kind == "tool_result":
                    task.history.append(proto.agent_message(
                        f"工具返回：{str(event.get('result', ''))[:500]}",
                        task_id=task.task_id, context_id=task.context_id))
                    task.updated_at = time.time()
                    self.store.save(task)
                elif kind == "message":
                    message = event.get("message") or {}
                    self._persist(message)
                    if message.get("role") == "user":
                        # 续写的新指令也进协议历史（新建任务的首条已在 create 入列）
                        task.history.append(proto.user_message(
                            str(message.get("content") or ""),
                            context_id=task.context_id, task_id=task.task_id))
                        self.store.save(task)
                elif kind == "error":
                    message = event.get("message") or "执行出错"
                    task.error = message
                    task.history.append(proto.agent_message(
                        message, task_id=task.task_id, context_id=task.context_id))
                    task.set_state(proto.FAILED, proto.agent_message(
                        message, task_id=task.task_id, context_id=task.context_id))
                    self.store.save(task)
                    return
                elif kind == "done":
                    answer = event.get("content") or "".join(answer_parts)
                    self._persist({"role": "assistant", "content": answer})
                    if answer:
                        # 答案只走 artifact。规范：「Messages SHOULD NOT be used to
                        # deliver task outputs」——再往 history 塞一条同文消息，
                        # 流式时会被当成过程消息重复推送一次（实测出现过）。
                        task.artifacts.append(proto.artifact_from_text(answer))
                    else:
                        task.history.append(proto.agent_message(
                            "（无输出）", task_id=task.task_id, context_id=task.context_id))
                    task.set_state(proto.COMPLETED)
                    self.store.save(task)
                    return

            # 循环正常结束但没收到 done（理论上不该发生）
            task.set_state(proto.COMPLETED)
            self.store.save(task)
        except Exception as exc:  # 兜底：绝不让任务永远停在 working
            logger.exception("A2A 任务 %s 执行失败", task.task_id)
            task.error = f"{type(exc).__name__}: {exc}"
            task.set_state(proto.FAILED, proto.agent_message(
                f"执行失败：{task.error}", task_id=task.task_id, context_id=task.context_id))
            self.store.save(task)
        finally:
            if hub is not None:
                try:
                    hub.close()
                except Exception:
                    pass
            with self._lock:
                self._threads.pop(task.task_id, None)

    def _persist(self, message: dict) -> None:
        if self._on_persist is None or not message:
            return
        try:
            self._on_persist(message)
        except Exception:  # 落库失败不该影响任务执行
            logger.exception("A2A 落库失败")

    # ---------- 等待 ----------

    def wait(self, task: proto.A2ATask, timeout: float = 120.0, poll: float = 0.1) -> proto.A2ATask:
        """阻塞直到任务终结或中断，用于 message/send（非流式）语义。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if task.terminal or task.state in proto.INTERRUPTED_STATES:
                return task
            time.sleep(poll)
        return task

    def join_all(self, timeout: float = 30.0) -> None:
        """等所有在跑的执行线程结束。

        用于测试收尾：`returnImmediately` 的任务会脱离请求继续写库，
        若此时测试库开始 flush，就会撞成 "database table is locked"。
        """
        with self._lock:
            threads = list(self._threads.values())
        deadline = time.time() + timeout
        for thread in threads:
            thread.join(timeout=max(0.0, deadline - time.time()))
