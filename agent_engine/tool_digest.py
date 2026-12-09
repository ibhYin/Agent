"""工具清单指纹：检测远程 MCP 服务的"描述变更"（rug pull 防护）。

威胁模型：MCP 工具的 description 是直接喂给 LLM 的指令文本。一个恶意服务
可以先提供人畜无害的描述拿到用户信任，之后悄悄把描述换成注入指令——
工具名不变，用户毫无察觉（所谓 rug pull）。防护思路很朴素：
把上次的清单指纹存下来，每次连接时重新计算并比对，变了就标出来让用户重新确认。

指纹覆盖 name + description + 参数 schema：任何一项被 LLM "看见"的内容
变了都算变更。description 在 mcp_client 里截断到 1024 字符后才进 schema，
指纹必须基于同一份截断后的文本——否则截断点附近的改动会被误报或漏报。
"""
import hashlib
import json


def tool_digest(tools: list[dict]) -> str:
    """计算一个服务的工具清单指纹。

    tools 是 mcp_client._list_tools_async() 的输出（OpenAI schema 格式，
    带 _mcp 内部字段）。排序后拼接——服务端返回顺序不稳定，顺序变化
    不该算"变更"。
    """
    parts = []
    for t in sorted(tools, key=lambda x: x["function"]["name"]):
        fn = t["function"]
        parts.append(json.dumps({
            "name": fn["name"],
            "description": fn.get("description", ""),
            "parameters": fn.get("parameters", {}),
        }, ensure_ascii=False, sort_keys=True))
    blob = "\n".join(parts)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
