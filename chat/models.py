"""对话消息持久化（SQLAlchemy 2.0，映射 Django 时代的既有表结构）。

表名/列名与 Django 迁移建出来的完全一致（chat_<模型名小写>），现有
db.sqlite3 直接复用，零数据迁移。payload 存完整 OpenAI 格式的消息 dict
（user / assistant / tool 三种角色），读出来可直接原样发给 LLM，
不需要二次转换。

时间戳口径：Django USE_TZ=True 在 sqlite 存 UTC 无时区字符串，所有写入
统一走 chat.db.utcnow()，保证与旧数据可直接比较/排序。

会话管理：读多写少的类方法各自开短会话（session_scope），返回的是
脱离会话的实例（expire_on_commit=False，属性已加载可安全读）；
需要读-改-写的调用方（视图层）自己拿 SessionLocal 开会话。
"""
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, JSON, String, Text, exists, select
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, session_scope, utcnow


class ChatMessage(Base):
    __tablename__ = "chat_chatmessage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    role: Mapped[str] = mapped_column(String(16))
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    @classmethod
    def exists_newer(cls, session_id: str, than: datetime) -> bool:
        """该会话在 than 之后是否还有新消息（resumable_for 的判定用）。"""
        with session_scope() as s:
            return bool(s.scalar(select(
                exists().where(cls.session_id == session_id,
                               cls.created_at > than))))


class ChatSession(Base):
    """一个会话。消息仍在 ChatMessage 里，本表只存会话级别的元信息。

    为什么单独一张表而不是从消息里推导：会话列表需要标题和排序，
    空会话（刚点"新对话"还没说话）也必须能出现在左栏里。
    """

    __tablename__ = "chat_chatsession"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(80), default="")
    # 规划模式（plan-and-execute，见 agent_engine/graph/planner.py）：
    # auto = 模型自己判断要不要拆步骤（默认）；plan = 每次都先规划；off = 普通循环
    ORCHESTRATION_CHOICES = [("auto", "自动"), ("plan", "规划"), ("off", "普通")]
    orchestration: Mapped[str] = mapped_column(String(8), default="auto")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    def message_count(self) -> int:
        from sqlalchemy import func
        with session_scope() as s:
            return s.scalar(
                select(func.count()).select_from(ChatMessage)
                .where(ChatMessage.session_id == self.session_id)) or 0

    def first_user_text(self) -> str:
        """取第一条用户消息作为标题兜底。"""
        with session_scope() as s:
            row = s.scalars(
                select(ChatMessage)
                .where(ChatMessage.session_id == self.session_id,
                       ChatMessage.role == "user")
                .order_by(ChatMessage.created_at).limit(1)
            ).first()
        if row is None:
            return ""
        text = row.payload.get("content") if isinstance(row.payload, dict) else ""
        return str(text) if text else ""


class LLMConfig(Base):
    """LLM 配置（单例表，只存一行）。api_key 加密存储，永不回传前端。"""

    __tablename__ = "chat_llmconfig"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    base_url: Mapped[str] = mapped_column(String(255), default="")
    api_key_encrypted: Mapped[str] = mapped_column(Text, default="")  # Fernet 密文
    model: Mapped[str] = mapped_column(String(128), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    @classmethod
    def singleton(cls):
        with session_scope() as s:
            row = s.scalars(select(cls).limit(1)).first()
            if row is not None:
                return row
            row = cls()
            s.add(row)
            s.flush()  # 默认值与 id 落定；提交由 session_scope 收尾
            return row


class MCPServerConfig(Base):
    """外部 MCP 服务配置（页面设置面板维护）。

    与项目根目录的 mcp.json 是两条独立的来源，合并时同名以本表为准
    （见 agent_engine/mcp/config.py::merge_specs）。
    这里不加密：配置里是启动命令和 URL，不含密钥；需要密钥的项目
    应通过 env 字段传递，而 env 在页面里不展示也不回显。
    """

    __tablename__ = "chat_mcpserverconfig"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    TRANSPORT_CHOICES = [("stdio", "stdio（本地进程）"), ("sse", "SSE（HTTP 长连接）")]

    name: Mapped[str] = mapped_column(String(32), unique=True)  # 工具名前缀，需唯一
    transport: Mapped[str] = mapped_column(String(8), default="stdio")
    command: Mapped[str] = mapped_column(String(255), default="")  # stdio：启动命令
    args: Mapped[list] = mapped_column(JSON, default=list)         # stdio：参数数组
    env: Mapped[dict] = mapped_column(JSON, default=dict)          # stdio：环境变量
    cwd: Mapped[str] = mapped_column(String(255), default="")      # stdio：工作目录
    url: Mapped[str] = mapped_column(String(512), default="")      # sse：端点地址
    # sse：随请求发送的 HTTP 头（鉴权用，如 Authorization）。同 env 一样
    # 值可能含密钥：页面只显示键名列表，永不回显值本身。
    headers: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # 工具清单指纹（rug pull 防护）：用户上次确认过的工具清单哈希。
    # 每次连接重新计算比对，变了就在管理页标出"工具描述已变更"。
    # 空串 = 从未确认过（新服务或历史数据），首次确认后写入。
    tool_digest: Mapped[str] = mapped_column(String(64), default="")
    tool_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    def to_spec(self):
        """转成引擎的 MCPServerSpec（chat 层负责把库行交给引擎，见
        agent_engine/mcp/config.py::load_specs 的 db_specs 参数）。"""
        from agent_engine.mcp.client import MCPServerSpec

        spec = MCPServerSpec.from_dict({
            "name": self.name,
            "transport": self.transport,
            "command": self.command,
            "args": self.args,
            "env": self.env,
            "cwd": self.cwd,
            "url": self.url,
            "headers": self.headers,
            "enabled": self.enabled,
        })
        return spec


def load_db_specs() -> list:
    """数据库里启用的 MCP 服务配置（原 agent_engine.mcp.config.load_db_specs，
    引擎解耦后搬到 chat 层：引擎不感知宿主的存储）。"""
    specs = []
    with session_scope() as s:
        rows = s.scalars(
            select(MCPServerConfig).where(MCPServerConfig.enabled == True)  # noqa: E712
            .order_by(MCPServerConfig.name)
        ).all()
    for row in rows:
        spec = row.to_spec()
        # validate() 返回错误说明（真值=有问题），与原实现口径一致
        if not spec.validate():
            specs.append(spec)
    return specs


class SkillMode(Base):
    """技能调用策略（按 slug 一行）。

    三档：both = 用户斜杠调用与模型自主加载均可（默认，无记录时同此）；
    explicit = 仅限用户 /技能名 显式调用，模型自主 load_skill 被拒、
    技能也不进 system prompt 索引；off = 停用，两种调用都拒绝。
    与 LLMConfig/MCPServerConfig 一样走"数据库优先"：改策略即时生效，
    不用重启（技能文档本身每次请求重扫，见 agent_engine/tools/skills.py）。
    """

    __tablename__ = "chat_skillmode"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    MODE_CHOICES = [("both", "均可"), ("explicit", "仅显式"), ("off", "停用")]

    slug: Mapped[str] = mapped_column(String(64), unique=True)
    mode: Mapped[str] = mapped_column(String(8), default="both")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    @classmethod
    def mode_for(cls, slug: str) -> str:
        """查某技能的策略；没有记录 = 用户从没改过 = both。"""
        with session_scope() as s:
            row = s.scalars(select(cls).where(cls.slug == slug)).first()
            return row.mode if row else "both"

    @classmethod
    def set_mode(cls, slug: str, mode: str) -> None:
        with session_scope() as s:
            row = s.scalars(select(cls).where(cls.slug == slug)).first()
            if row is None:
                s.add(cls(slug=slug, mode=mode))
            else:
                row.mode = mode


class AgentRun(Base):
    """一次 agent 运行（聊天轮次或 A2A 任务）的持久化记录——断点续跑的锚点。

    为什么单独一张表：ChatMessage 只记"对话说了什么"，不记"这次运行跑到哪了"。
    断点续跑需要三样东西，都放这里的 checkpoint JSONField 里：
    - 迭代游标（iteration）：MAX_ITERATIONS 预算跨中断连续，恢复后不会多出一轮新预算
    - 累计 token（usage）：恢复后继续累加，成本统计不重不漏
    - 审批等待（awaiting）：暂停在等决策时的挂起工具调用

    已完成的消息不需要进 checkpoint——它们走 message 事件实时落库在
    ChatMessage 里，恢复时用 load_for_model 重建即可。唯一的例外是
    "未完成工具批次"：最后一条 assistant 消息的 tool_calls 里哪些还没结果，
    从落库消息里就能推导出来，引擎恢复时只补跑缺的那几个。

    state 里可恢复的是 interrupted（进程重启/连接中断）和 awaiting_input
    （A2A 任务暂停等审批决策）；completed/failed/canceled 是终态。
    A2A 协议面上 interrupted/awaiting_input 都映射为 TASK_STATE_INPUT_REQUIRED
    ——对客户端来说语义一致：带 taskId 发消息即可继续。
    """

    __tablename__ = "chat_agentrun"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    KIND_CHOICES = [("chat", "网页聊天"), ("a2a", "A2A 任务")]
    STATE_CHOICES = [
        ("running", "执行中"),
        ("completed", "已完成"),
        ("failed", "失败"),
        ("canceled", "已取消"),
        ("interrupted", "已中断"),
        ("awaiting_input", "等待输入"),
    ]
    RESUMABLE_STATES = ["interrupted", "awaiting_input"]

    run_id: Mapped[str] = mapped_column(String(64), unique=True)  # A2A 场景 = task_id
    kind: Mapped[str] = mapped_column(String(8))
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    state: Mapped[str] = mapped_column(String(16), default="running")
    error: Mapped[str] = mapped_column(Text, default="")
    iteration: Mapped[int] = mapped_column(Integer, default=0)
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    artifacts: Mapped[list] = mapped_column(JSON, default=list)  # A2A 任务产物
    checkpoint: Mapped[dict] = mapped_column(JSON, default=dict)
    # A2A 专有：协议面的过程转录与最后一条状态说明（GetTask 水合用）。
    # 对话本体仍在 ChatMessage（两种 kind 共用），这里只是任务自己的视图。
    history: Mapped[list] = mapped_column(JSON, default=list)
    status_message: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    @classmethod
    def resumable_for(cls, session_id: str):
        """某会话最近一条可恢复的运行；后面又聊过新内容就不算数。

        断点续跑的意义是"把这轮话说完"：如果会话里已经出现了更新的消息
        （用户开了新一轮），旧断点继续跑会把旧回答插到新对话中间，语义
        就乱了——所以只认"还是最新动静"的断点。
        """
        with session_scope() as s:
            run = s.scalars(
                select(cls)
                .where(cls.session_id == session_id,
                       cls.state.in_(cls.RESUMABLE_STATES))
                .order_by(cls.id.desc()).limit(1)
            ).first()
            if run is None:
                return None
            # 会话里有比这条运行更新的消息 → 断点已过期
            if ChatMessage.exists_newer(session_id, than=run.updated_at):
                return None
            return run


class ChatCompaction(Base):
    """一次「把最老的一段压成摘要」的记录。

    为什么单独一张表、而不是往 ChatMessage 里插一条摘要消息：那样
    `/chat/history` 和右栏回放会把它当成一条真实对话显示出来。
    压缩是「发给模型时的视图」，不是对话本身，所以单独存。

    covers_until 是已摘要的最后一条 ChatMessage.id。下一轮取历史时，
    只要取它之后的消息、再把 summary 拼在最前面即可——这就是
    「摘要只算一次、之后逐轮复用」的全部机制，没有它就得每轮重算摘要。
    """

    __tablename__ = "chat_chatcompaction"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    covers_until: Mapped[int] = mapped_column(BigInteger)  # 已摘要到的 ChatMessage.id
    summary: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    @classmethod
    def latest(cls, session_id: str):
        with session_scope() as s:
            return s.scalars(
                select(cls).where(cls.session_id == session_id)
                .order_by(cls.id.desc()).limit(1)
            ).first()
