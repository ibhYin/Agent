"""请求级日志中间件：为每个 HTTP 请求生成 request_id，进出各打一条日志。

request_id 写进 glassbox.logging_kit 的 contextvars，之后本次请求里
（包括工作线程，只要宿主用 copy_context 显式携带）的所有日志都自动带上它，
配合响应头 X-Request-ID 可以把"用户看到的错误"和"日志里的记录"对上号。

迁移自 Django 新式中间件，改为纯 ASGI 形态，行为逐条对应：
- 响应头在 http.response.start 时追加（对应 Django 的 response["X-Request-ID"]）
- ASGI 下响应体在中间件 await 返回之前流经 send_wrapper，所以"开始时清上下文、
  结束不清"的裁决仍然成立：SSE 流式日志（persist/track/终态）都带得上 ID
"""
import logging
import time
import uuid

from starlette.datastructures import MutableHeaders

from glassbox.logging_kit import update_log_context

logger = logging.getLogger(__name__)

# 这些前缀不记请求日志：静态资源没有排障价值，反而刷屏
_SKIP_PREFIXES = ("/static/",)


class RequestLoggingMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope["path"]
        if any(path.startswith(prefix) for prefix in _SKIP_PREFIXES):
            await self.app(scope, receive, send)
            return

        # 线程/任务复用会带着上一个请求的关联 ID 进来：先清干净再发新 ID。
        # 不在请求结束清：SSE 的流在中间件返回之前就逐块消费完了，
        # 那部分日志（persist/track/终态）还要靠这份上下文
        update_log_context(request_id="", session_id="", run_id="", task_id="")
        request_id = uuid.uuid4().hex[:12]
        update_log_context(request_id=request_id)

        method = scope.get("method", "-")
        client = scope.get("client")
        ip = client[0] if client else "-"
        started = time.perf_counter()
        status = 0

        async def send_wrapper(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                headers.append("X-Request-ID", request_id)
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            duration_ms = (time.perf_counter() - started) * 1000
            logger.error("%s %s -> 异常 %s: %s (%.1fms)", method, path,
                         type(exc).__name__, exc, duration_ms,
                         extra={"method": method, "path": path,
                                "duration_ms": round(duration_ms, 1),
                                "ip": ip},
                         exc_info=True)
            raise
        duration_ms = (time.perf_counter() - started) * 1000
        logger.info("%s %s -> %s (%.1fms)", method, path, status, duration_ms,
                    extra={"method": method, "path": path,
                           "status": status,
                           "duration_ms": round(duration_ms, 1),
                           "ip": ip})
