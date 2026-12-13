"""请求级日志中间件：为每个 HTTP 请求生成 request_id，进出各打一条日志。

request_id 写进 glassbox.logging_kit 的 contextvars，之后本次请求里
（包括工作线程，只要宿主用 copy_context 显式携带）的所有日志都自动带上它，
配合响应头 X-Request-ID 可以把"用户看到的错误"和"日志里的记录"对上号。
"""
import logging
import time
import uuid

from glassbox.logging_kit import update_log_context

logger = logging.getLogger(__name__)

# 这些前缀不记请求日志：静态资源没有排障价值，反而刷屏
_SKIP_PREFIXES = ("/static/",)


class RequestLoggingMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path
        if any(path.startswith(prefix) for prefix in _SKIP_PREFIXES):
            return self.get_response(request)

        # 线程复用会带着上一个请求的关联 ID 进来：先清干净再发新 ID。
        # 不在请求结束清：SSE 的流在中间件返回之后才被 WSGI 层逐块消费，
        # 那部分日志（persist/track/终态）还要靠这份上下文
        update_log_context(request_id="", session_id="", run_id="", task_id="")
        request_id = uuid.uuid4().hex[:12]
        update_log_context(request_id=request_id)
        started = time.perf_counter()
        try:
            response = self.get_response(request)
        except Exception as exc:
            # Django 会继续走标准异常页/500 流程，这里只负责留下带堆栈的记录；
            # 异常文本并进 message，"错在哪"grep 一眼可见（scrub 兜底打码密钥形态）
            duration_ms = (time.perf_counter() - started) * 1000
            logger.error("%s %s -> 异常 %s: %s (%.1fms)", request.method, path,
                         type(exc).__name__, exc, duration_ms,
                         extra={"method": request.method, "path": path,
                                "duration_ms": round(duration_ms, 1),
                                "ip": request.META.get("REMOTE_ADDR", "-")},
                         exc_info=True)
            raise
        duration_ms = (time.perf_counter() - started) * 1000
        logger.info("%s %s -> %s (%.1fms)", request.method, path,
                    response.status_code, duration_ms,
                    extra={"method": request.method, "path": path,
                           "status": response.status_code,
                           "duration_ms": round(duration_ms, 1),
                           "ip": request.META.get("REMOTE_ADDR", "-")})
        response["X-Request-ID"] = request_id
        return response
