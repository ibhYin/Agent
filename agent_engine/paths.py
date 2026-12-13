"""项目根目录。

只做一件事：给出 PROJECT_ROOT。不读 .env、不导入任何别的模块——独立的 MCP 服务进程
也会导入它（经 tools/registry.py、mcp/servers/common.py），不能在 import 时产生副作用。
"""
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
