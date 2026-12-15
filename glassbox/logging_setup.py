"""结构化日志装配：把 logging_kit 的过滤器/格式器接到两个 handler 上。

与 Django 时代 settings.LOGGING 的 dictConfig 逐项对应：
- 控制台人类可读（开发实时看），logs/app.jsonl 按天轮转 JSON（保留 14 天）
- 关联 ID 由 ContextFilter 在 handler 侧注入，脱敏由 SecretScrubFilter 兜底
- 级别归属：ERROR=异常/失败，WARNING=重试/取消/审批拒绝，INFO=请求/LLM/工具/耗时，
  DEBUG=事件明细与截断预览；LOG_LEVEL 环境变量整体调档
"""
import logging.config
import os
from pathlib import Path

from glassbox.config import BASE_DIR

LOG_LEVEL = os.environ.get('LOG_LEVEL', 'INFO').upper()

LOG_DIR = BASE_DIR / 'logs'
LOG_DIR.mkdir(exist_ok=True)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {
        'context': {'()': 'glassbox.logging_kit.ContextFilter'},
        'scrub': {'()': 'glassbox.logging_kit.SecretScrubFilter'},
    },
    'formatters': {
        # 控制台：带关联 ID 的人类可读行（四个 ID 缺失时显示 "-"）
        'console': {
            'format': '{asctime} {levelname} [{name}] {request_id}/{session_id}/{run_id}/{task_id} {message}',
            'style': '{',
            'datefmt': '%m-%d %H:%M:%S',
        },
        'json': {'()': 'glassbox.logging_kit.JsonFormatter'},
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'stream': 'ext://sys.stdout',
            'filters': ['context', 'scrub'],
            'formatter': 'console',
        },
        'file': {
            'class': 'logging.handlers.TimedRotatingFileHandler',
            'filename': str(LOG_DIR / 'app.jsonl'),
            'when': 'midnight',
            'backupCount': 14,
            'encoding': 'utf-8',
            'delay': True,
            'filters': ['context', 'scrub'],
            'formatter': 'json',
        },
    },
    'root': {'handlers': ['console', 'file'], 'level': LOG_LEVEL},
}


def setup_logging() -> None:
    """装配 root 日志管线。应用入口与测试里显式调用一次。"""
    logging.config.dictConfig(LOGGING)
