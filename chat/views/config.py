"""LLM 配置：读取当前生效值、保存（key 加密存库）。"""
from fastapi import APIRouter, Body, Request
from sqlalchemy import select

from agent_engine import config
from ..crypto import encrypt_secret
from ..db import session_scope
from ..models import LLMConfig
from .responses import json_response

router = APIRouter(prefix="/chat")


@router.get("/config")
async def current_config(request: Request):
    """返回当前生效配置（数据库优先，空值回退 .env）；api_key 只返回是否已配置，绝不回传明文。"""
    db_config = LLMConfig.singleton()
    env_cfg = config.get_config()
    has_db_key = bool(db_config.api_key_encrypted)
    return json_response({
        "base_url": db_config.base_url or env_cfg["base_url"],
        "model": db_config.model or env_cfg["model"],
        "api_key_configured": has_db_key or bool(env_cfg["api_key"]),
        "source": "数据库" if (db_config.base_url or db_config.model or has_db_key) else ".env",
    })


@router.post("/config-save")
async def config_save(request: Request, data: dict = Body(default={})):
    with session_scope() as s:
        db_config = s.scalars(select(LLMConfig).limit(1)).first()
        if db_config is None:
            db_config = LLMConfig()
            s.add(db_config)
            s.flush()
        for field in ("base_url", "model"):
            value = str(data.get(field, "")).strip()
            if value:
                setattr(db_config, field, value)
        api_key = str(data.get("api_key", "")).strip()
        if api_key:  # 留空 = 不修改已保存的 key
            db_config.api_key_encrypted = encrypt_secret(api_key)
    return json_response({"ok": True})
