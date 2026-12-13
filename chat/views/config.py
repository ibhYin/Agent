"""LLM 配置：读取当前生效值、保存（key 加密存库）。"""

import json
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from agent_engine import config
from ..crypto import encrypt_secret
from ..models import LLMConfig

def current_config(request):
    """返回当前生效配置（数据库优先，空值回退 .env）；api_key 只返回是否已配置，绝不回传明文。"""
    db_config = LLMConfig.singleton()
    env_cfg = config.get_config()
    has_db_key = bool(db_config.api_key_encrypted)
    return JsonResponse({
        "base_url": db_config.base_url or env_cfg["base_url"],
        "model": db_config.model or env_cfg["model"],
        "api_key_configured": has_db_key or bool(env_cfg["api_key"]),
        "source": "数据库" if (db_config.base_url or db_config.model or has_db_key) else ".env",
    })


# 本地学习项目用 @csrf_exempt 简化（前端无需处理 token）；
# 生产环境应删除该装饰器，并在前端通过 {% csrf_token %} + X-CSRFToken 头校验。
@csrf_exempt
def config_save(request):
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    db_config = LLMConfig.singleton()
    for field in ("base_url", "model"):
        value = str(data.get(field, "")).strip()
        if value:
            setattr(db_config, field, value)
    api_key = str(data.get("api_key", "")).strip()
    if api_key:  # 留空 = 不修改已保存的 key
        db_config.api_key_encrypted = encrypt_secret(api_key)
    db_config.save()
    return JsonResponse({"ok": True})
