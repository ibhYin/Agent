"""一个最小的 A2A v1.0 客户端：只用标准库，照着 /a2a/guide 说的做。

用途有两个：
1. 证明「外部 agent 确实能连上本项目」——不是靠服务端测试自证
2. 当照着 guide 写客户端的参考实现

只用 urllib，不引入 httpx，方便复制到任何地方跑：

    python -m agent_engine.a2a_client "现在几点了？"
"""
import json
import sys
import urllib.request

VERSION = "1.0"


class A2AClient:
    def __init__(self, base_url: str = "http://127.0.0.1:8000", timeout: float = 180.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._id = 0

    # ---------- 发现 ----------

    def agent_card(self) -> dict:
        with urllib.request.urlopen(f"{self.base_url}/agent-card.json",
                                    timeout=self.timeout) as resp:
            return json.load(resp)

    def connection_guide(self) -> dict:
        with urllib.request.urlopen(f"{self.base_url}/a2a/guide", timeout=self.timeout) as resp:
            return json.load(resp)

    def interface(self) -> dict:
        """按卡片挑一个 JSONRPC 接口（v1.0：协议版本在 supportedInterfaces 里）。"""
        card = self.agent_card()
        for iface in card.get("supportedInterfaces") or []:
            if iface.get("protocolBinding") == "JSONRPC":
                return iface
        raise RuntimeError("该 agent 没有声明 JSONRPC 接口")

    # ---------- RPC ----------

    def _post(self, method: str, params: dict) -> dict:
        self._id += 1
        body = json.dumps({
            "jsonrpc": "2.0", "id": self._id, "method": method, "params": params,
        }).encode()
        req = urllib.request.Request(
            f"{self.base_url}/a2a", data=body, method="POST",
            headers={"Content-Type": "application/json", "A2A-Version": VERSION},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            payload = json.load(resp)
        if "error" in payload:
            err = payload["error"]
            raise RuntimeError(f"{method} 失败：{err['code']} {err['message']}")
        return payload["result"]

    def send_message(self, text: str, context_id: str | None = None) -> dict:
        message = {"messageId": f"m-{self._id + 1}", "role": "ROLE_USER",
                   "parts": [{"text": text}]}
        if context_id:
            message["contextId"] = context_id
        # v1.0：SendMessageResponse 是 oneof {task, message}
        return self._post("SendMessage", {"message": message})

    def send_streaming(self, text: str, context_id: str | None = None):
        """逐条 yield StreamResponse（task / message / statusUpdate / artifactUpdate）。"""
        self._id += 1
        message = {"messageId": f"m-{self._id}", "role": "ROLE_USER", "parts": [{"text": text}]}
        if context_id:
            message["contextId"] = context_id
        body = json.dumps({"jsonrpc": "2.0", "id": self._id,
                           "method": "SendStreamingMessage",
                           "params": {"message": message}}).encode()
        req = urllib.request.Request(
            f"{self.base_url}/a2a", data=body, method="POST",
            headers={"Content-Type": "application/json", "A2A-Version": VERSION},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            for raw in resp:
                line = raw.decode().strip()
                if not line.startswith("data: "):
                    continue
                payload = json.loads(line[6:])
                if "error" in payload:
                    raise RuntimeError(payload["error"]["message"])
                yield payload["result"]

    def get_task(self, task_id: str, history_length: int | None = None) -> dict:
        params = {"id": task_id}
        if history_length is not None:
            params["historyLength"] = history_length
        return self._post("GetTask", params)

    def list_tasks(self, context_id: str | None = None, page_size: int = 20) -> dict:
        params = {"pageSize": page_size}
        if context_id:
            params["contextId"] = context_id
        return self._post("ListTasks", params)

    def cancel_task(self, task_id: str) -> dict:
        return self._post("CancelTask", {"id": task_id})


def _text_of(task: dict) -> str:
    for artifact in task.get("artifacts") or []:
        for part in artifact.get("parts") or []:
            if part.get("text"):
                return part["text"]
    return ""


def main(argv: list[str]) -> int:
    prompt = " ".join(argv[1:]) or "现在几点了？"
    client = A2AClient()

    card = client.agent_card()
    iface = client.interface()
    print(f"发现：{card['name']} / {iface['protocolBinding']} {iface['protocolVersion']}")
    print(f"      技能 {[s['id'] for s in card['skills']]}")
    print(f"      文档 {card.get('documentationUrl')}")

    print(f"\n> {prompt}")
    result = client.send_message(prompt)
    task = result["task"]
    print(f"状态：{task['status']['state']}")
    print(f"回答：{_text_of(task)}")

    # 关键验证：任务跑完之后，产物还能从 GetTask 拿回来
    again = client.get_task(task["id"])
    print(f"复取：{again['status']['state']}，artifacts {len(again['artifacts'])} 个"
          f"（{'一致' if again['artifacts'] == task['artifacts'] else '不一致！'}）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
