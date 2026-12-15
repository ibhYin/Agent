"""外部 MCP 服务的配置与状态：增删改查、试连、启停、内置服务、工具清单指纹。"""

import json
import logging
from pathlib import Path
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from agent_engine.mcp.client import MCPClient, MCPServerSpec
from agent_engine.mcp.config import load_file_specs, load_specs
from agent_engine.mcp.servers import builtin_specs
from agent_engine.tools.digest import tool_digest
from ..models import MCPServerConfig, load_db_specs

from .common import _json_body

logger = logging.getLogger(__name__)

def _spec_to_dict(spec: MCPServerSpec, source: str) -> dict:
    return {
        "name": spec.name,
        "transport": spec.transport,
        "command": spec.command,
        "args": spec.args,
        "cwd": spec.cwd or "",
        "url": spec.url,
        "enabled": spec.enabled,
        "source": source,
        # env/headers 可能含密钥，只说明有几个键，不回传值
        "env_keys": sorted(spec.env.keys()),
        "header_keys": sorted(spec.headers.keys()),
    }


def _cwd_problem(spec: MCPServerSpec) -> str:
    """stdio 服务的 cwd 必须是真实存在的目录；返回错误说明，没问题返回空串。

    空的 cwd 是合法的（继承当前进程的工作目录），不在这里拦。
    """
    if spec.transport != "stdio" or not spec.cwd:
        return ""
    if not Path(spec.cwd).is_dir():
        return (f"工作目录不存在：{spec.cwd}。"
                "仓库改名或搬家后，旧配置里的绝对路径会失效，"
                "请改成当前项目根目录（内置服务可点「更新配置」自动修正）。")
    return ""


def mcp_list(request):
    """列出所有服务：数据库的在前（可编辑），文件的在后（只读）。"""
    db_specs = []
    for row in MCPServerConfig.objects.all():
        db_specs.append(_spec_to_dict(MCPServerSpec.from_dict({
            "name": row.name, "transport": row.transport, "command": row.command,
            "args": row.args, "env": row.env, "cwd": row.cwd, "url": row.url,
            "headers": row.headers, "enabled": row.enabled,
        }), "database"))
    file_specs = [_spec_to_dict(s, "file") for s in load_file_specs()]
    return JsonResponse({"servers": db_specs + file_specs})


# 本地学习项目用 @csrf_exempt 简化；生产环境应改为 token 校验。
@csrf_exempt
def mcp_save(request):
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    spec = MCPServerSpec.from_dict(data)
    error = spec.validate()
    if error:
        return JsonResponse({"error": error}, status=400)

    # 工作目录不存在时立刻拦下，而不是存进去等下次连接才炸：
    # 子进程用这个 cwd 启动会直接 FileNotFoundError，而报错要到点「测试」时才出现，
    # 中间那段时间界面看起来一切正常。仓库改过名（agent_ybh -> glassbox）导致
    # 存量配置全部指向旧目录，就是这么发生的。
    cwd_error = _cwd_problem(spec)
    if cwd_error:
        return JsonResponse({"error": cwd_error}, status=400)

    existing = MCPServerConfig.objects.filter(name=spec.name).first()
    # 面板回显不回传 env/headers 值（可能含密钥）；表单留空表示"保持原样"，不是清空
    env = data.get("env") if "env" in data else (existing.env if existing else {})
    headers = data.get("headers") if "headers" in data else (existing.headers if existing else {})
    # 同理：编辑已停用的服务不应悄悄把它重新启用
    enabled = data.get("enabled", existing.enabled if existing else True)

    row, created = MCPServerConfig.objects.update_or_create(
        name=spec.name,
        defaults={
            "transport": spec.transport,
            "command": spec.command,
            "args": spec.args,
            "env": env if isinstance(env, dict) else {},
            "headers": headers if isinstance(headers, dict) else {},
            "cwd": spec.cwd or "",
            "url": spec.url,
            "enabled": bool(enabled),
        },
    )
    # 只记 name/transport：env/headers 的值可能含密钥，与 _spec_to_dict 的
    # "只回显键名" 口径一致。注意 extra 不能用 "name"/"created"（LogRecord 保留属性）
    logger.info("MCP 服务配置已%s", "创建" if created else "更新",
                extra={"event": "mcp_config_saved", "server_name": row.name,
                       "transport": spec.transport})
    return JsonResponse({"ok": True, "created": created, "name": row.name})


@csrf_exempt
def mcp_delete(request):
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    name = str(data.get("name", "")).strip()
    deleted, _ = MCPServerConfig.objects.filter(name=name).delete()
    if not deleted:
        # 明确区分：可能它只存在于 mcp.json（文件里的本页面删不掉）
        return JsonResponse({"error": f"数据库里没有服务 {name}（mcp.json 里的服务请直接改文件）"}, status=404)
    logger.info("MCP 服务配置已删除",
                extra={"event": "mcp_config_deleted", "server_name": name})
    return JsonResponse({"ok": True})


@csrf_exempt
def mcp_test(request):
    """试连一个服务并列出工具，用于设置面板的"测试连接"。"""
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    spec = MCPServerSpec.from_dict(data)
    error = spec.validate()
    if error:
        return JsonResponse({"ok": False, "error": error}, status=400)

    client = MCPClient(spec, timeout=15.0)
    try:
        remote = client.connect()
        return JsonResponse({
            "ok": True,
            "tools": [
                {"name": t["function"]["name"], "description": t["function"]["description"]}
                for t in remote
            ],
        })
    except Exception as e:
        return JsonResponse({"ok": False, "error": f"{type(e).__name__}: {e}"})
    finally:
        client.close()


def mcp_builtin(request):
    """内置本地 MCP 目录（文件系统 / SQLite），并标注是否已经添加过。

    除了 installed，还给出 stale：数据库里存的 cwd/env 与内置定义现算出来的
    值不一致。仓库改名或搬家后，存量配置会全部变成 stale——服务连不上，
    但界面上只显示一条 FileNotFoundError，看不出是"该重新同步了"。
    """
    rows = {r.name: r for r in MCPServerConfig.objects.all()}
    installed = set(rows) | {s.name for s in load_file_specs()}
    items = []
    for spec in builtin_specs():
        spec["installed"] = spec["name"] in installed
        row = rows.get(spec["name"])
        # 没安装过就谈不上 stale（按钮本来就是"添加"）
        spec["stale"] = bool(row) and (
            (row.cwd or "") != spec["cwd"]
            or (row.env or {}) != spec["env"]
            or list(row.args or []) != list(spec["args"])
        )
        items.append(spec)
    return JsonResponse({"builtins": items})


@csrf_exempt
def mcp_confirm_tools(request):
    """用户确认一个服务当前的工具清单（rug pull 防护的确认动作）。

    POST /chat/mcp/confirm  {"name": "...", "digest": "..."}
    服务端会用数据库里存的配置现场重连一次、重算清单指纹，必须与请求里的
    digest 一致才接受——确认的是"用户刚看到的那份清单"。如果用户看完
    检测结果清单又变了（服务端行为就是这样的），这个请求会被拒绝，
    让他重新看一遍再确认。只对数据库来源生效；mcp.json 的服务没有存储位。
    """
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = _json_body(request)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    name = str(data.get("name", "")).strip()
    digest = str(data.get("digest", "")).strip()
    if not name or not digest:
        return JsonResponse({"error": "缺少 name 或 digest"}, status=400)

    row = MCPServerConfig.objects.filter(name=name).first()
    if row is None:
        return JsonResponse({"error": "服务不存在（mcp.json 来源的服务不支持确认）"}, status=404)

    # 现场重连重算：确认动作不能信客户端报上来的清单
    spec = next((s for s in load_specs(db_specs=load_db_specs()) if s.name == name), None)
    if spec is None:
        return JsonResponse({"error": "服务不存在或已停用"}, status=404)
    client = MCPClient(spec, timeout=15.0)
    try:
        remote = client.connect()
        current = tool_digest(remote)
    except Exception as e:
        return JsonResponse({"ok": False, "error": f"连接失败，无法确认：{e}"}, status=502)
    finally:
        client.close()

    if current != digest:
        return JsonResponse({
            "ok": False,
            "error": "清单与检测时不一致（服务端又变了），请重新检测后再确认",
        }, status=409)

    row.tool_digest = current
    row.tool_confirmed_at = timezone.now()
    row.save(update_fields=["tool_digest", "tool_confirmed_at"])
    return JsonResponse({"ok": True, "digest_state": "confirmed",
                         "tool_digest": current,
                         "tool_confirmed_at": row.tool_confirmed_at.isoformat()})


@csrf_exempt
def mcp_toggle(request):
    """启用 / 停用一个数据库里的服务；mcp.json 的只读，不能从页面停用。"""
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    name = str(data.get("name", "")).strip()
    enabled = bool(data.get("enabled", True))
    row = MCPServerConfig.objects.filter(name=name).first()
    if row is None:
        return JsonResponse({"error": f"数据库里没有服务 {name}（mcp.json 里的服务请直接改文件）"}, status=404)

    row.enabled = enabled
    row.save(update_fields=["enabled"])
    return JsonResponse({"ok": True, "name": name, "enabled": enabled})


@csrf_exempt
def mcp_test_stored(request):
    """按名字测试一个已保存的服务（会带上数据库里的 env，不回传 env 本身）。"""
    if request.method != "POST":
        return JsonResponse({"error": "仅支持 POST"}, status=405)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "请求体不是合法 JSON"}, status=400)

    name = str(data.get("name", "")).strip()
    spec = next((s for s in load_specs(db_specs=load_db_specs()) if s.name == name), None)
    if spec is None:
        return JsonResponse({"ok": False, "error": "服务不存在或已停用"}, status=404)

    client = MCPClient(spec, timeout=15.0)
    try:
        remote = client.connect()
        payload = {
            "ok": True,
            "tools": [
                {
                    "name": t["_mcp"]["tool"],
                    "description": t["function"]["description"],
                    "parameters": t["function"]["parameters"],
                }
                for t in remote
            ],
        }
        payload.update(_tool_digest_payload(spec.name, remote))
        return JsonResponse(payload)
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)})
    finally:
        client.close()


def _digest_state(row, digest: str) -> str:
    """比对指纹，返回三态：confirmed（未变）/ changed（变了）/ new（从未确认）。"""
    if row is None or not row.tool_digest:
        return "new"
    return "confirmed" if row.tool_digest == digest else "changed"


def _tool_digest_payload(name: str, tools: list[dict]) -> dict:
    """给 mcp_status / mcp_test_stored 共用的指纹字段。"""
    digest = tool_digest(tools)
    row = MCPServerConfig.objects.filter(name=name).first()
    return {"tool_digest": digest, "digest_state": _digest_state(row, digest),
            "tool_confirmed_at": row.tool_confirmed_at.isoformat() if (row and row.tool_confirmed_at) else None}


def mcp_status(request):
    """逐个连接已启用的服务，返回状态、耗时与工具清单（管理页初次加载用）。

    串行连接：本地 2–3 个服务，每个约 1–2 秒；并发化会引入线程池与调试成本，
    暂时不值得。单个服务失败只记录，不影响其他服务。
    """
    import time

    db_names = set(MCPServerConfig.objects.values_list("name", flat=True))
    file_names = {s.name for s in load_file_specs()}

    servers = []
    for spec in load_specs(db_specs=load_db_specs()):
        started = time.perf_counter()
        client = MCPClient(spec, timeout=15.0)
        item = {
            "name": spec.name,
            "transport": spec.transport,
            "command": spec.command,
            "args": spec.args,
            "url": spec.url,
            "cwd": spec.cwd or "",
            "source": "database" if spec.name in db_names else "file" if spec.name in file_names else "builtin",
            "enabled": True,
            "ok": False,
            "tools": [],
            "error": "",
        }
        try:
            tools = client.connect()
            item["ok"] = True
            item["tools"] = [
                {
                    "name": t["_mcp"]["tool"],
                    "description": t["function"]["description"],
                    "parameters": t["function"]["parameters"],
                }
                for t in tools
            ]
            # rug pull 检测：与用户上次确认的清单指纹比对
            item.update(_tool_digest_payload(spec.name, tools))
        except Exception as e:
            item["error"] = str(e)
        finally:
            client.close()
            item["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        servers.append(item)

    return JsonResponse({"servers": servers})
