"""Jinja2 模板环境：加载 chat/templates/，页面路由共用这一个实例。

迁移自 Django 模板后端。模板里保留的 {% include "chat/..." %} 与
Django 时代写法一致（loader 根目录就是 chat/templates/）。
"""
from pathlib import Path

from fastapi.templating import Jinja2Templates

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "chat" / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
