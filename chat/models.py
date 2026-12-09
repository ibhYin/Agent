"""对话消息持久化（sqlite）。

payload 存完整 OpenAI 格式的消息 dict（user / assistant / tool 三种角色），
读出来可直接原样发给 LLM，不需要二次转换。
"""
from django.db import models


class ChatMessage(models.Model):
    session_id = models.CharField(max_length=64, db_index=True)
    role = models.CharField(max_length=16)
    payload = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]


class ChatSession(models.Model):
    """一个会话。消息仍在 ChatMessage 里，本表只存会话级别的元信息。

    为什么单独一张表而不是从消息里推导：会话列表需要标题和排序，
    空会话（刚点"新对话"还没说话）也必须能出现在左栏里。
    """

    session_id = models.CharField(max_length=64, unique=True, db_index=True)
    title = models.CharField(max_length=80, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]

    def message_count(self) -> int:
        return ChatMessage.objects.filter(session_id=self.session_id).count()

    def first_user_text(self) -> str:
        """取第一条用户消息作为标题兜底。"""
        for m in ChatMessage.objects.filter(session_id=self.session_id, role="user").order_by("created_at")[:1]:
            text = m.payload.get("content") if isinstance(m.payload, dict) else ""
            if text:
                return str(text)
        return ""


class LLMConfig(models.Model):
    """LLM 配置（单例表，只存一行）。api_key 加密存储，永不回传前端。"""

    base_url = models.CharField(max_length=255, blank=True)
    api_key_encrypted = models.TextField(blank=True)  # Fernet 密文
    model = models.CharField(max_length=128, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def singleton(cls):
        return cls.objects.first() or cls.objects.create()


class MCPServerConfig(models.Model):
    """外部 MCP 服务配置（页面设置面板维护）。

    与项目根目录的 mcp.json 是两条独立的来源，合并时同名以本表为准
    （见 agent_engine/mcp_config.py::merge_specs）。
    这里不加密：配置里是启动命令和 URL，不含密钥；需要密钥的项目
    应通过 env 字段传递，而 env 在页面里不展示也不回显。
    """

    TRANSPORT_CHOICES = [("stdio", "stdio（本地进程）"), ("sse", "SSE（HTTP 长连接）")]

    name = models.CharField(max_length=32, unique=True)  # 工具名前缀，需唯一
    transport = models.CharField(max_length=8, choices=TRANSPORT_CHOICES, default="stdio")
    command = models.CharField(max_length=255, blank=True)  # stdio：启动命令
    args = models.JSONField(default=list, blank=True)       # stdio：参数数组
    env = models.JSONField(default=dict, blank=True)        # stdio：环境变量
    cwd = models.CharField(max_length=255, blank=True)      # stdio：工作目录
    url = models.CharField(max_length=512, blank=True)      # sse：端点地址
    # sse：随请求发送的 HTTP 头（鉴权用，如 Authorization）。同 env 一样
    # 值可能含密钥：页面只显示键名列表，永不回显值本身。
    headers = models.JSONField(default=dict, blank=True)
    enabled = models.BooleanField(default=True)
    # 工具清单指纹（rug pull 防护）：用户上次确认过的工具清单哈希。
    # 每次连接重新计算比对，变了就在管理页标出"工具描述已变更"。
    # 空串 = 从未确认过（新服务或历史数据），首次确认后写入。
    tool_digest = models.CharField(max_length=64, blank=True, default="")
    tool_confirmed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]



class SkillMode(models.Model):
    """技能调用策略（按 slug 一行）。

    三档：both = 用户斜杠调用与模型自主加载均可（默认，无记录时同此）；
    explicit = 仅限用户 /技能名 显式调用，模型自主 load_skill 被拒、
    技能也不进 system prompt 索引；off = 停用，两种调用都拒绝。
    与 LLMConfig/MCPServerConfig 一样走"数据库优先"：改策略即时生效，
    不用重启（技能文档本身每次请求重扫，见 agent_engine/skills.py）。
    """

    MODE_CHOICES = [("both", "均可"), ("explicit", "仅显式"), ("off", "停用")]

    slug = models.CharField(max_length=64, unique=True)
    mode = models.CharField(max_length=8, choices=MODE_CHOICES, default="both")
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def mode_for(cls, slug: str) -> str:
        """查某技能的策略；没有记录 = 用户从没改过 = both。"""
        row = cls.objects.filter(slug=slug).first()
        return row.mode if row else "both"

    @classmethod
    def set_mode(cls, slug: str, mode: str) -> None:
        cls.objects.update_or_create(slug=slug, defaults={"mode": mode})


class ChatCompaction(models.Model):
    """一次「把最老的一段压成摘要」的记录。

    为什么单独一张表、而不是往 ChatMessage 里插一条摘要消息：那样
    `/chat/history` 和右栏回放会把它当成一条真实对话显示出来。
    压缩是「发给模型时的视图」，不是对话本身，所以单独存。

    covers_until 是已摘要的最后一条 ChatMessage.id。下一轮取历史时，
    只要取它之后的消息、再把 summary 拼在最前面即可——这就是
    「摘要只算一次、之后逐轮复用」的全部机制，没有它就得每轮重算摘要。
    """

    session_id = models.CharField(max_length=64, db_index=True)
    covers_until = models.BigIntegerField()   # 已摘要到的 ChatMessage.id
    summary = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]

    @classmethod
    def latest(cls, session_id: str):
        return cls.objects.filter(session_id=session_id).order_by("-id").first()
