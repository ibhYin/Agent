"""JSON 响应形状：与 Django JsonResponse 的字节输出对齐。

错误形状统一 {"error": ...}（前端 api.js 从 data.error 提取）；中文默认
按 Django 的 ensure_ascii=True 输出（转义成 unicode 序列），需要原文的应用
在调用点显式传 ensure_ascii=False（原 architecture_data 就是这么传的）。
"""
import json

from fastapi import Response


def json_response(data, status_code: int = 200, ensure_ascii: bool = True) -> Response:
    return Response(
        content=json.dumps(data, ensure_ascii=ensure_ascii),
        status_code=status_code,
        media_type="application/json",
    )
