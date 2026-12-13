"""视图共用的小工具。"""

import json

def _json_body(request):
    """解析 JSON body；空 body 视为 {}，方便"新建会话"这类无参数请求。"""
    if not request.body:
        return {}
    return json.loads(request.body)
