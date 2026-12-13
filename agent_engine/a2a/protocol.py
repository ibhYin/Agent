"""A2A（Agent2Agent）协议层：消息构造、状态机与 JSON-RPC 封装。

只做"协议翻译"，不碰 Django、也不调 LLM——这样能单独测。

关键差异（与 MCP 对比）：
- MCP：一个调用一个函数，无状态，返回文本
- A2A：一个 **Task** 有生命周期，可多轮、可取消、有产物（artifact）

这里按 **A2A v1.0** 的线格式实现。v1.0 相对 v0.2.5 是破坏性变更，本文件
刻意不复刻旧格式，理由见每一处注释：

1. 去掉 `kind` 判别字段：Part 与流事件都改成"成员名即类型"
   （`{"text": "..."}`、`{"statusUpdate": {...}}`）
2. 枚举改 SCREAMING_SNAKE_CASE：`TASK_STATE_COMPLETED`、`ROLE_AGENT`
3. 流事件去掉 `final`：终态由"客户端收到终态就关流"表达
4. AgentCard：`protocolVersion` 下沉到 `supportedInterfaces[].protocolVersion`
5. 方法名 PascalCase：`SendMessage` / `GetTask` / `ListTasks` / `CancelTask`
6. 错误 data 改用 google.rpc.ErrorInfo 形态（带 `@type`）
"""
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

# 本服务对外的协议版本。语义版本 Major.Minor 是 A2A-Version 头的格式。
PROTOCOL_VERSION = "1.0"
PROTOCOL_MAJOR_MINOR = "1.0"

# Task 状态机（v1.0 用 ProtoJSON 的 SCREAMING_SNAKE_CASE）
TASK_STATE_UNSPECIFIED = "TASK_STATE_UNSPECIFIED"
SUBMITTED = "TASK_STATE_SUBMITTED"
WORKING = "TASK_STATE_WORKING"
COMPLETED = "TASK_STATE_COMPLETED"
FAILED = "TASK_STATE_FAILED"
CANCELED = "TASK_STATE_CANCELED"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
REJECTED = "TASK_STATE_REJECTED"
AUTH_REQUIRED = "TASK_STATE_AUTH_REQUIRED"

TERMINAL_STATES = {COMPLETED, FAILED, CANCELED, REJECTED}
INTERRUPTED_STATES = {INPUT_REQUIRED, AUTH_REQUIRED}
ALL_STATES = {
    TASK_STATE_UNSPECIFIED, SUBMITTED, WORKING, COMPLETED,
    FAILED, CANCELED, INPUT_REQUIRED, REJECTED, AUTH_REQUIRED,
}

# Role 枚举
ROLE_USER = "ROLE_USER"
ROLE_AGENT = "ROLE_AGENT"

# v1.0 只有 PascalCase 一套方法名。旧名（message/send 等）在 v1.0 里已不是
# 合法方法名，这里保留映射只是为了让还在用 v0.2.5 客户端的人拿到一条
# 可读的报错，而不是冷冰冰的 -32601。
METHOD_ALIASES = {
    "SendMessage": "SendMessage",
    "SendStreamingMessage": "SendStreamingMessage",
    "GetTask": "GetTask",
    "ListTasks": "ListTasks",
    "CancelTask": "CancelTask",
    "SubscribeToTask": "SubscribeToTask",
    # 下面这些本服务不实现，但**必须**认识方法名：不认识就会退化成
    # -32601 MethodNotFound，而规范要求按能力声明报 -32003 / -32004。
    "CreateTaskPushNotificationConfig": "CreateTaskPushNotificationConfig",
    "GetTaskPushNotificationConfig": "GetTaskPushNotificationConfig",
    "ListTaskPushNotificationConfigs": "ListTaskPushNotificationConfigs",
    "DeleteTaskPushNotificationConfig": "DeleteTaskPushNotificationConfig",
    "GetExtendedAgentCard": "GetExtendedAgentCard",
}

# 推送通知配置相关的四个方法（卡片刻意声明 pushNotifications=false）
PUSH_NOTIFICATION_METHODS = frozenset({
    "CreateTaskPushNotificationConfig",
    "GetTaskPushNotificationConfig",
    "ListTaskPushNotificationConfigs",
    "DeleteTaskPushNotificationConfig",
})

# 旧方法名 → 新方法名，用于给出迁移提示
LEGACY_METHODS = {
    "message/send": "SendMessage",
    "message/stream": "SendStreamingMessage",
    "tasks/get": "GetTask",
    "tasks/list": "ListTasks",
    "tasks/cancel": "CancelTask",
    "tasks/resubscribe": "SubscribeToTask",
}


def now_iso() -> str:
    """ISO 8601，带毫秒（v1.0 要求毫秒精度）。"""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class A2ATask:
    """一个 A2A 任务。contextId 对应本项目的一个 ChatSession，用来延续多轮对话。"""

    task_id: str
    context_id: str
    state: str = SUBMITTED
    status_message: dict | None = None
    artifacts: list[dict] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    # 取消标记：执行线程只检查它，不强行杀线程。Event 而不是布尔值，
    # 是因为 run_agent 的退避等待要能被它立刻唤醒（Event.wait）。
    cancel_event: threading.Event = field(default_factory=threading.Event)

    @property
    def cancel_requested(self) -> bool:
        return self.cancel_event.is_set()

    @cancel_requested.setter
    def cancel_requested(self, value: bool) -> None:
        if value:
            self.cancel_event.set()
        else:
            self.cancel_event.clear()
    error: str = ""
    # 状态时间戳：必须是"状态最后一次变化"的时间，不是"这次读取"的时间。
    # 早先在 to_dict 里现取 now()，导致同一个任务每次 GetTask 的 timestamp
    # 都在往前走，客户端无法用它判断是否真有更新（规范也用它排序 ListTasks）。
    status_timestamp: str = field(default_factory=now_iso)
    # 引擎检查点（checkpoint.make_checkpoint 的形状）：断点续跑的游标。
    # TaskRunner 在每个 checkpoint/paused 事件时更新，TaskStore.save 落库；
    # 恢复时宿主从这里还原 ResumePoint。内存态与持久化态共用这一个字段。
    checkpoint: dict = field(default_factory=dict)

    def set_state(self, state: str, message: dict | None = None) -> None:
        self.state = state
        self.status_message = message
        self.updated_at = time.time()
        self.status_timestamp = now_iso()

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def to_dict(self, history_length: int | None = None, include_artifacts: bool = True) -> dict:
        history = self.history
        if history_length is not None:
            # v1.0 §3.2.4：0 表示不要 history（字段 SHOULD 省略）
            history = history[-history_length:] if history_length > 0 else []
        status = {"state": self.state, "timestamp": self.status_timestamp}
        if self.status_message:
            status["message"] = self.status_message
        data = {
            "id": self.task_id,
            "contextId": self.context_id,
            "status": status,
            "history": history,
            "metadata": {"project": "agent-ybh", "protocol": PROTOCOL_VERSION},
        }
        # v1.0 §3.1.4：ListTasks 在 includeArtifacts=false 时**必须整字段省略**，
        # 不能给空数组。GetTask / SendMessage 没有这个开关，总是带 artifacts。
        if include_artifacts:
            data["artifacts"] = self.artifacts
        if history_length == 0:
            data.pop("history")
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "A2ATask":
        """从持久化快照重建任务（TaskStore.snapshot 的形状，跨重启水合用）。

        注意这不是 to_dict 的逆运算：to_dict 产的是 A2A 协议线格式
        （id/contextId/status/...），这里是内部持久化形状（task_id/state/
        created_at 的 epoch 浮点/...）。cancel_event 不落库——线程对象
        无法跨进程，恢复时给一个全新的（未取消）。
        """
        return cls(
            task_id=data.get("task_id") or "",
            context_id=data.get("context_id") or "",
            state=data.get("state") or SUBMITTED,
            status_message=data.get("status_message"),
            artifacts=list(data.get("artifacts") or []),
            history=list(data.get("history") or []),
            created_at=float(data.get("created_at") or time.time()),
            updated_at=float(data.get("updated_at") or time.time()),
            error=data.get("error") or "",
            status_timestamp=data.get("status_timestamp") or now_iso(),
            checkpoint=dict(data.get("checkpoint") or {}),
        )


# ---------------------------------------------------------------------------
# Message / Part 构造（v1.0：无 kind，成员名即类型）
# ---------------------------------------------------------------------------

def text_part(text: str) -> dict:
    return {"text": text}


def data_part(data) -> dict:
    return {"data": data, "mediaType": "application/json"}


def agent_message(text: str, *, task_id: str, context_id: str, message_id: str | None = None) -> dict:
    return {
        "messageId": message_id or new_id("msg"),
        "role": ROLE_AGENT,
        "parts": [text_part(text)],
        "taskId": task_id,
        "contextId": context_id,
    }


def user_message(text: str, *, context_id: str | None = None,
                 task_id: str | None = None, message_id: str | None = None) -> dict:
    msg = {
        "messageId": message_id or new_id("msg"),
        "role": ROLE_USER,
        "parts": [text_part(text)],
    }
    if context_id:
        msg["contextId"] = context_id
    if task_id:
        msg["taskId"] = task_id
    return msg


def extract_text(message: dict) -> str:
    """从 A2A Message 里取出纯文本；支持 text / data 两类 part。

    v1.0 没有 `kind`，靠成员存在性判别：有 `text` 就是文本，有 `data` 就是结构化。
    只取文字是有意的：本项目的能力都吃文本输入，文件与结构化输入
    目前没有语义化的处理方式，强行接受反而会误导调用方。
    """
    parts = message.get("parts") or []
    chunks = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("text") is not None:
            text = part.get("text")
            if text:
                chunks.append(str(text))
        elif part.get("data") is not None:
            import json
            chunks.append(json.dumps(part["data"], ensure_ascii=False))
        elif part.get("raw") is not None or part.get("url") is not None:
            # v1.0 的文件 part：本项目不处理文件内容，但要让调用方知道被忽略了
            chunks.append(f"[未处理的文件 part：{part.get('filename') or part.get('url') or 'raw'}]")
    return "\n".join(chunks).strip()


def has_non_text_parts(message: dict) -> bool:
    for part in message.get("parts") or []:
        if isinstance(part, dict) and (part.get("raw") is not None or part.get("url") is not None):
            return True
    return False


# ---------------------------------------------------------------------------
# JSON-RPC
# ---------------------------------------------------------------------------

def rpc_result(request_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def rpc_error(request_id, code: int, message: str, data=None) -> dict:
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def error_info(reason: str, domain: str = "a2a-protocol.org", metadata: dict | None = None) -> dict:
    """v1.0 的错误详情：data 数组里每个对象必须带 `@type`。"""
    info = {
        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
        "reason": reason,
        "domain": domain,
    }
    if metadata:
        info["metadata"] = metadata
    return info


def bad_request(violations: list[dict]) -> dict:
    return {
        "@type": "type.googleapis.com/google.rpc.BadRequest",
        "fieldViolations": violations,
    }


# 常用错误码：-32602 参数问题，-32601 方法不存在，-32603 内部错误
ERROR_PARSE = -32700
ERROR_INVALID_REQUEST = -32600
ERROR_METHOD_NOT_FOUND = -32601
ERROR_INVALID_PARAMS = -32602
ERROR_INTERNAL = -32603
# A2A 专有错误码（v1.0 §5.4 映射表）
ERROR_TASK_NOT_FOUND = -32001
ERROR_TASK_NOT_CANCELABLE = -32002
ERROR_PUSH_NOT_SUPPORTED = -32003
ERROR_UNSUPPORTED_OPERATION = -32004
ERROR_CONTENT_TYPE_NOT_SUPPORTED = -32005
ERROR_INVALID_AGENT_RESPONSE = -32006
ERROR_EXTENDED_CARD_NOT_CONFIGURED = -32007
ERROR_EXTENSION_SUPPORT_REQUIRED = -32008
ERROR_VERSION_NOT_SUPPORTED = -32009


# ---------------------------------------------------------------------------
# 流事件（v1.0：StreamResponse 包装，无 kind、无 final）
# ---------------------------------------------------------------------------

def stream_task(task: A2ATask, history_length: int | None = None) -> dict:
    return {"task": task.to_dict(history_length)}


def stream_status(task: A2ATask, message: dict | None = None) -> dict:
    """状态更新事件。

    `message` 参数是**过程消息**的载体（"调用工具 calculate" 之类）。
    v1.0 规范把这类信息归为 Status Messages —— 附在 status 上，
    而不是另发一条 `message` 事件。原因见 a2a_views 里的注释：
    官方 SDK 收到裸 `message` 事件就认为流结束。

    时间戳：带过程消息时是"这条消息产生的时刻"；不带消息（纯状态变化）
    时复用任务自己的状态时间戳，与 GetTask 看到的完全一致。
    """
    timestamp = now_iso() if message is not None else task.status_timestamp
    status = {"state": task.state, "timestamp": timestamp}
    if message is not None:
        status["message"] = message
    elif task.status_message:
        status["message"] = task.status_message
    return {
        "statusUpdate": {
            "taskId": task.task_id,
            "contextId": task.context_id,
            "status": status,
        }
    }


def stream_artifact(task: A2ATask, artifact: dict, append: bool = False, last_chunk: bool = True) -> dict:
    return {
        "artifactUpdate": {
            "taskId": task.task_id,
            "contextId": task.context_id,
            "artifact": artifact,
            "append": append,
            "lastChunk": last_chunk,
        }
    }


def stream_message(message: dict) -> dict:
    return {"message": message}


def is_terminal_status_event(payload: dict) -> bool:
    update = payload.get("statusUpdate") or {}
    return (update.get("status") or {}).get("state") in TERMINAL_STATES


def artifact_from_text(text: str, name: str = "answer") -> dict:
    return {
        "artifactId": new_id("art"),
        "name": name,
        "parts": [text_part(text)],
    }


# ---------------------------------------------------------------------------
# Agent Card（v1.0 结构）
# ---------------------------------------------------------------------------

def build_agent_card(base_url: str, model_name: str = "", tool_names: list[str] | None = None,
                     documentation_url: str | None = None) -> dict:
    """生成 AgentCard。skills 描述"能做什么"，由工具清单推导，无需手写维护。

    v1.0 的卡片结构与 0.2.5 有三处硬差异，都照 proto 定义写：
    - 顶层不再有 `protocolVersion` / `url` / `preferredTransport`，
      统一由 `supportedInterfaces` 描述（第一项即首选）
    - `capabilities.extendedAgentCard` 取代顶层 `supportsAuthenticatedExtendedCard`
    - `stateTransitionHistory` 已被移除
    """
    tool_names = tool_names or []
    root = base_url.rstrip("/")

    skills = [
        {
            "id": "agentic-loop",
            "name": "带工具的多步推理",
            "description": "接收一句自然语言任务，自动决定调用哪些工具，多步执行后给出结论。",
            "tags": ["reasoning", "tool-use", "agentic-loop"],
            "examples": [
                "现在几点了？",
                "计算 (3+5)*7 然后告诉我结果",
            ],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain"],
        },
    ]
    if any(name.endswith("__query") or name.endswith("__list_tables") for name in tool_names):
        skills.append({
            "id": "sqlite-query",
            "name": "SQLite 只读查询",
            "description": "在本地 SQLite 数据库上执行只读 SQL，返回表结构或查询结果。",
            "tags": ["sql", "database", "read-only"],
            "examples": ["orders 表有多少条记录？", "列出所有表"],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain"],
        })
    if any("list_files" in name or "read_text" in name for name in tool_names):
        skills.append({
            "id": "filesystem",
            "name": "受限目录文件操作",
            "description": "在沙箱目录内列目录、读文本、按内容搜索。",
            "tags": ["files", "search"],
            "examples": ["列一下工作区里有哪些文件", "在文件里搜'预算'"],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain"],
        })

    card = {
        "name": "智能体 MVP",
        "description": "手写 Agentic Loop 的本地智能体：自带工具与 MCP 客户端，"
                       "能完成计算、取时间、受限文件读写与 SQLite 只读查询。",
        "version": "1.0.0",
        "supportedInterfaces": [
            {
                "url": root + "/a2a",
                "protocolBinding": "JSONRPC",
                "protocolVersion": PROTOCOL_MAJOR_MINOR,
            },
        ],
        "capabilities": {
            "streaming": True,
            "pushNotifications": False,
            "extendedAgentCard": False,
        },
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": skills,
    }
    if documentation_url:
        # v1.0 的 documentationUrl：告诉客户端去哪读"怎么连我"
        card["documentationUrl"] = documentation_url
    if model_name:
        card["metadata"] = {"model": model_name}
    return card


def build_connection_guide(base_url: str) -> dict:
    """「怎么规范地连上我」——机器可读 + 人可读。

    卡片本身只声明能力，具体怎么调用（方法名、信封、SSE 形态、版本头）
    散在规范里，客户端作者要翻半天。这里把本项目实际支持的那一小撮
    整理成一份可直接照抄的说明书。
    """
    root = base_url.rstrip("/")
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "endpoints": {
            "agentCard": root + "/agent-card.json",
            "agentCardWellKnown": root + "/.well-known/agent-card.json",
            "rpc": root + "/a2a",
        },
        "transport": {
            "binding": "JSONRPC",
            "httpMethod": "POST",
            "contentType": "application/json",
            "note": "JSON-RPC 2.0 信封；GET /a2a 返回 405，用于提示用 POST。",
        },
        "requiredHeaders": {
            "Content-Type": "application/json",
            "A2A-Version": PROTOCOL_MAJOR_MINOR,
        },
        "optionalHeaders": {
            "A2A-Extensions": "逗号分隔的扩展 URI；本服务未实现任何扩展，可省略。",
        },
        "methods": [
            {
                "method": "SendMessage",
                "blocking": True,
                "params": {
                    "message": {
                        "messageId": "<string>",
                        "role": "ROLE_USER",
                        "parts": [{"text": "<你的问题>"}],
                    },
                    "configuration": {"returnImmediately": False},
                },
                "returns": "SendMessageResponse：{task} 或 {message}",
                "notes": "默认阻塞到终态（completed / failed / canceled / rejected）。",
            },
            {
                "method": "SendStreamingMessage",
                "blocking": False,
                "params": "同 SendMessage",
                "returns": "text/event-stream，每条 data 是一个完整 JSON-RPC 响应，"
                           "result 形如 {task} / {message} / {statusUpdate} / {artifactUpdate}",
                "notes": "流在终态 statusUpdate 之后由服务端关闭；不再有 final 字段。",
            },
            {
                "method": "GetTask",
                "params": {"id": "<taskId>", "historyLength": 10},
                "returns": "Task",
                "notes": "historyLength 缺省不限；0 表示不要 history（字段省略）。",
            },
            {
                "method": "ListTasks",
                "params": {"contextId": "<可选>", "status": "<可选 TaskState>",
                           "pageSize": 20, "pageToken": "<可选游标>",
                           "historyLength": 10, "includeArtifacts": False},
                "returns": "ListTasksResponse：{tasks, nextPageToken, pageSize, totalSize}",
                "notes": "游标分页，pageSize 上限 100，默认 50；"
                         "includeArtifacts 默认 false，此时每个 Task 里 artifacts 字段整体省略。",
            },
            {
                "method": "CancelTask",
                "params": {"id": "<taskId>"},
                "returns": "Task",
                "notes": "只置取消标记，由执行循环在下一轮迭代边界退出；对终态任务返回 -32002。",
            },
        ],
        "notSupported": {
            "SubscribeToTask": "-32004 UnsupportedOperationError（未实现流重订阅）",
            "CreateTaskPushNotificationConfig": "-32003 PushNotificationNotSupportedError",
            "GetTaskPushNotificationConfig": "-32003",
            "ListTaskPushNotificationConfigs": "-32003",
            "DeleteTaskPushNotificationConfig": "-32003",
            "GetExtendedAgentCard": "-32004 UnsupportedOperationError"
                                    "（capabilities.extendedAgentCard = false）",
            "gRPC / HTTP+JSON 绑定": "仅实现了 JSONRPC 绑定",
        },
        "semantics": {
            "contextId": "映射到本项目的一个 ChatSession，同一 contextId 的第二轮会带上历史，"
                         "可以在网页左栏看到并接着聊。",
            "taskId": "本服务**不支持**在同一个任务内续写：message 上带 taskId 会报 -32004，"
                      "并提示改用 contextId 开启新一轮（新任务，但历史随 contextId 带过去）。"
                      "这是刻意的：一个 Task 对应一次完整的 run_agent，"
                      "没有 interrupted 状态可中断后续写，假装支持反而会丢上下文。",
            "taskState": "TASK_STATE_SUBMITTED / _WORKING / _COMPLETED / _FAILED / _CANCELED / "
                         "_REJECTED，TASK_STATE_INPUT_REQUIRED 与 _AUTH_REQUIRED 已定义但未使用。",
            "artifact": "最终答案是名为 answer 的 artifact；流式与非流式都会保留在任务上，"
                        "之后仍可用 GetTask 取回。",
            "errorShape": "error.data 是数组，每项带 @type（google.rpc.ErrorInfo / BadRequest）。",
            "capabilities": "pushNotifications=false → 推送相关方法报 -32003；"
                            "extendedAgentCard=false → GetExtendedAgentCard 报 -32004。"
                            "这与「方法不存在」(-32601) 是两回事。",
            "auth": "本地服务当前无鉴权，只监听 127.0.0.1。",
        },
        "quickstart": {
            "curl": (
                f"curl -X POST {root}/a2a"
                " -H 'Content-Type: application/json'"
                f" -H 'A2A-Version: {PROTOCOL_MAJOR_MINOR}'"
                " -d '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"SendMessage\","
                "\"params\":{\"message\":{\"messageId\":\"m1\",\"role\":\"ROLE_USER\","
                "\"parts\":[{\"text\":\"现在几点了？\"}]}}}'"
            ),
            "python": (
                "import httpx\n"
                f"resp = httpx.post('{root}/a2a', json={{\n"
                '    "jsonrpc": "2.0", "id": 1, "method": "SendMessage",\n'
                '    "params": {"message": {"messageId": "m1", "role": "ROLE_USER",\n'
                '               "parts": [{"text": "现在几点了？"}]}},\n'
                f'}}, headers={{"A2A-Version": "{PROTOCOL_MAJOR_MINOR}"}}, timeout=180)\n'
                "task = resp.json()[\"result\"][\"task\"]\n"
                "print(task[\"status\"][\"state\"], task[\"artifacts\"][0][\"parts\"][0][\"text\"])"
            ),
        },
        "versioning": {
            "current": PROTOCOL_VERSION,
            "header": "A2A-Version: Major.Minor；不支持的版本返回 -32009 VersionNotSupportedError",
            "note": "显式发版本头是为了在协议升级后行为确定：本服务按 1.0 的语义解析请求。",
        },
    }
