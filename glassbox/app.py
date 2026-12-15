"""FastAPI 应用装配：日志、静态托管、页面路由、错误形状、启动清扫。

迁移自 glassbox/{settings,urls}.py + chat/apps.py::ready()。
单进程约束：工具审批（进程内登记表）与 A2A 任务队列（进程内 TaskStore）
都依赖进程内存，必须以单 worker 运行（uvicorn 不加 --workers）。
"""
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from sqlalchemy import update
from starlette.exceptions import HTTPException as StarletteHTTPException

from chat.middleware import RequestLoggingMiddleware
from chat.views.responses import json_response
from glassbox.logging_setup import setup_logging

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def sweep_stale_runs() -> int:
    """把 state=running 的运行记录标记为 interrupted（断点续跑的启动清扫）。

    进程被杀时工作线程来不及落终态，库里会留下 running 的运行。它们实际
    已经死了——重启后由这里统一翻成 interrupted，页面上才可能出现
    「继续执行」按钮。返回改写的行数（供日志/测试断言）。
    """
    import logging

    from chat.db import session_scope
    from chat.models import AgentRun

    logger = logging.getLogger(__name__)
    with session_scope() as s:
        updated = s.execute(
            update(AgentRun).where(AgentRun.state == "running")
            .values(state="interrupted")).rowcount
    if updated:
        logger.warning("启动清扫： %d 条 running 运行标记为 interrupted（上次进程未正常收尾）", updated)
    return updated


@asynccontextmanager
async def _lifespan(app: FastAPI):
    # 对应 Django 时代 apps.py::ready() 在 runserver 子进程里的清扫。
    # 表还不存在（全新克隆首次启动 create_all 之前）等情况不能挡住启动。
    try:
        sweep_stale_runs()
    except Exception:
        import logging
        logging.getLogger(__name__).exception("启动清扫失败，跳过")
    yield


def create_app() -> FastAPI:
    setup_logging()
    # docs/openapi 是 FastAPI 的赠品，Django 时代没有这些路由，关掉保持 URL 面 404 语义
    app = FastAPI(title="智能体 MVP", lifespan=_lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    app.add_middleware(RequestLoggingMiddleware)

    # 静态资源 URL 与 Django 时代完全一致：/static/chat/...
    app.mount("/static", StaticFiles(directory=str(PROJECT_ROOT / "chat" / "static")),
              name="static")

    from chat.views import routers
    for router in routers:
        app.include_router(router)

    from chat.a2a_views import router as a2a_router
    app.include_router(a2a_router)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        # 前端 api.js 从 data.error 提取错误文本，404/405 等框架级错误也要这个形状
        return json_response({"error": str(exc.detail)}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        # 视图用 Body(default={}) 收请求体，走到这里几乎都是"body 不是合法 JSON"
        # ——与 Django 时代 _json_body 抛 JSONDecodeError 后的 400 形状一致
        return json_response({"error": "请求体不是合法 JSON"}, status_code=400)

    return app


app = create_app()
