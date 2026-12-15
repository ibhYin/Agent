"""应用级配置常量：密钥、数据库位置、目录。

FastAPI 迁移后 glassbox 只剩「配置 + 日志」两件事（logging 见 logging_setup.py）。
这里不放任何框架 import，测试与工具脚本可以零副作用地读取。
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# 原 Django settings.SECRET_KEY 的字面量，逐字搬运、不能改动：
# chat/crypto.py 用它派生 Fernet 密钥，字面量一变，数据库里已加密的
# API Key 就永久解不开了。名字里的 django-insecure- 前缀只是历史遗留。
SECRET_KEY = 'django-insecure-)qlaa_v-b$ho7owwtl=+w!bna%%zv_b+6br!8gq^31197i-!+b'

# 数据库位置。AGENT_DB 环境变量给测试/端到端验证换库用（真实库零改动套路）。
DB_PATH = Path(os.environ.get("AGENT_DB") or (BASE_DIR / "db.sqlite3"))
