"""技能列表与各技能的调用策略。"""
from fastapi import APIRouter, Body, Request

from agent_engine.graph.react import _ensure_skills, get_skill_library
from ..models import SkillMode
from .responses import json_response

router = APIRouter(prefix="/chat")


@router.get("/skills")
async def skills(request: Request):
    """技能列表 + 各自的调用策略。设置面板的「技能」tab 用。

    与 /chat/tools 同理先调 _ensure_skills()：保证冷启动时技能已扫描、
    load_skill 工具已注册。策略从 SkillMode 表逐个查，没记录 = both。
    """
    _ensure_skills(SkillMode.mode_for)
    items = []
    for s in get_skill_library().load_all():
        items.append({
            "slug": s.slug,
            "name": s.name,
            "description": s.description,
            "when": s.when,
            "mode": SkillMode.mode_for(s.slug),
        })
    return json_response({"skills": items})


@router.post("/skills-mode")
async def skill_mode_save(request: Request, data: dict = Body(default={})):
    """设置一个技能的调用策略。POST {"slug": "...", "mode": "both"|"explicit"|"off"}"""
    slug = str(data.get("slug", "")).strip()
    mode = str(data.get("mode", "")).strip()
    if not slug:
        return json_response({"error": "slug 不能为空"}, status_code=400)
    if mode not in ("both", "explicit", "off"):
        return json_response({"error": "mode 必须是 both / explicit / off"}, status_code=400)
    # 只允许给已知技能设模式，防手滑拼出永远不生效的孤儿记录
    if get_skill_library().get(slug) is None:
        return json_response({"error": f"没有名为 {slug} 的技能"}, status_code=404)

    SkillMode.set_mode(slug, mode)
    return json_response({"ok": True, "slug": slug, "mode": mode})
