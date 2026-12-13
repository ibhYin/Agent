"""技能列表与各技能的调用策略。"""

import json
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from agent_engine.graph.react import _ensure_skills, get_skill_library
from ..models import SkillMode

from .common import _json_body

def skills(request):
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
    return JsonResponse({"skills": items})


@csrf_exempt
def skill_mode_save(request):
    """设置一个技能的调用策略。POST {"slug": "...", "mode": "both"|"explicit"|"off"}"""
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = _json_body(request)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    slug = str(data.get("slug", "")).strip()
    mode = str(data.get("mode", "")).strip()
    if not slug:
        return JsonResponse({"error": "slug 不能为空"}, status=400)
    if mode not in ("both", "explicit", "off"):
        return JsonResponse({"error": "mode 必须是 both / explicit / off"}, status=400)
    # 只允许给已知技能设模式，防手滑拼出永远不生效的孤儿记录
    if get_skill_library().get(slug) is None:
        return JsonResponse({"error": f"没有名为 {slug} 的技能"}, status=404)

    SkillMode.set_mode(slug, mode)
    return JsonResponse({"ok": True, "slug": slug, "mode": mode})
