import logging
import sys

from django.apps import AppConfig

logger = logging.getLogger(__name__)


def sweep_stale_runs() -> int:
    """把 state=running 的运行记录标记为 interrupted（断点续跑的启动清扫）。

    进程被杀时工作线程来不及落终态，库里会留下 running 的运行。它们实际
    已经死了——重启后由这里统一翻成 interrupted，页面上才可能出现
    「继续执行」按钮。返回改写的行数（供日志/测试断言）。
    """
    from .models import AgentRun

    updated = AgentRun.objects.filter(state="running").update(state="interrupted")
    if updated:
        logger.warning("启动清扫： %d 条 running 运行标记为 interrupted（上次进程未正常收尾）", updated)
    return updated


class ChatConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'chat'

    def ready(self):
        # 只在真正的服务进程里清扫：RUN_MAIN 区分 runserver 的 autoreload
        # 主/子进程（主进程不跑应用代码），"test" 在 argv 里说明是测试运行——
        # 测试库每例重建，清扫没有意义还会污染隔离性。
        import os

        if os.environ.get("RUN_MAIN") != "true" or "test" in sys.argv:
            return
        try:
            sweep_stale_runs()
        except Exception:  # 表还不存在（首次启动未 migrate）等：不能挡住启动
            logger.exception("启动清扫失败，跳过")
