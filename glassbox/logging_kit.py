"""结构化日志基建：关联 ID 上下文、JSON formatter、脱敏兜底。

设计约定：

- 关联 ID（request_id/session_id/run_id/task_id）用 contextvars 承载，
  宿主（Django 中间件/视图）负责写入；ContextFilter 在 handler 侧统一
  注入 record。因此 agent_engine 这类纯 Python 模块零改动即可把宿主
  设置的 ID 带进自己的日志。
- 注意 contextvars 不跨 threading.Thread 传播：跨线程由宿主用
  contextvars.copy_context() + ctx.run(...) 显式携带（见 chat/views/stream.py）。
- 默认不记正文：业务打点只记元数据（长度/工具名/状态/耗时），
  truncated() 仅供 DEBUG 级截断预览使用。
- SecretScrubFilter 是最后一道兜底网：即使某个调用点失误，
  常见密钥形态（sk- 令牌、Bearer、api_key/authorization 键值）也会被打码。
  它不能替代"不往日志里放密钥"的调用点纪律。
"""
import contextvars
import json
import logging
import re
from datetime import datetime

# 四个关联字段的规范顺序；JSON 输出与 record 注入都按它来
CONTEXT_FIELDS = ("request_id", "session_id", "run_id", "task_id")

_request_id: contextvars.ContextVar = contextvars.ContextVar("log_request_id", default="")
_session_id: contextvars.ContextVar = contextvars.ContextVar("log_session_id", default="")
_run_id: contextvars.ContextVar = contextvars.ContextVar("log_run_id", default="")
_task_id: contextvars.ContextVar = contextvars.ContextVar("log_task_id", default="")

_CONTEXT_VARS = {
    "request_id": _request_id,
    "session_id": _session_id,
    "run_id": _run_id,
    "task_id": _task_id,
}


def update_log_context(**fields) -> None:
    """写入关联 ID 上下文。只更新传入的字段；空串/None 视为清除该字段。"""
    for key, var in _CONTEXT_VARS.items():
        if key in fields:
            var.set(fields[key] or "")


class ContextFilter(logging.Filter):
    """把关联 ID 注入 record（缺失补 "-"），供两个 handler 的格式化共用。"""

    def filter(self, record: logging.LogRecord) -> bool:
        for field, var in _CONTEXT_VARS.items():
            setattr(record, field, var.get() or "-")
        return True


class JsonFormatter(logging.Formatter):
    """单行 JSON：一行一条记录，机器可读，字段稳定可 grep/采集。"""

    # 不进 extras 的标准属性；CONTEXT_FIELDS 单独输出，避免混进 extras
    _STD_ATTRS = frozenset({
        "name", "msg", "args", "levelname", "levelno", "pathname",
        "filename", "module", "exc_info", "exc_text", "stack_info",
        "lineno", "funcName", "created", "msecs", "relativeCreated",
        "thread", "threadName", "processName", "process", "taskName",
        "message", "asctime", *CONTEXT_FIELDS,
    })

    def format(self, record: logging.LogRecord) -> str:
        data = {
            "time": datetime.fromtimestamp(record.created).astimezone()
                            .isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            **{field: getattr(record, field, "-") for field in CONTEXT_FIELDS},
            "module": record.module,
            "lineno": record.lineno,
            "func": record.funcName,
        }
        for key, value in record.__dict__.items():
            if key not in self._STD_ATTRS and not key.startswith("_"):
                data[key] = value
        if record.exc_info:
            data["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False, default=str)


# 兜底脱敏规则：命中即替换。顺序敏感——先按值形态抹（Bearer），再按键抹。
# sk- 令牌要求 ≥32 位连续字符：真实 OpenAI 令牌远长于此；放宽会把本项目
# task_id（task- + 16 位 hex）之类误伤成 ***，排障 grep 反而满屏误报
_SECRET_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9]{32,}"), "sk-***"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~-]+"), "Bearer ***"),
    (re.compile(r"(?i)\b(api[_-]key|authorization)\s*[=:]\s*\S+"), r"\1=***"),
]


class SecretScrubFilter(logging.Filter):
    """对最终消息文本做密钥打码；有占位参数时先插值成纯文本再统一处理。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            # 先插值，避免只扫 msg 漏掉参数里的密钥；此后 record 自带完整文本
            record.msg = record.getMessage()
            record.args = None
        for pattern, repl in _SECRET_PATTERNS:
            record.msg = pattern.sub(repl, record.msg)
        return True


def truncated(text, limit: int = 200) -> str:
    """DEBUG 级截断预览专用：超长加省略标记。业务打点默认不调用它记正文。"""
    text = str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"…(截断，共 {len(text)} 字符)"
