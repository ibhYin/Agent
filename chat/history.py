"""发给模型的那份历史：摘要 + 摘要点之后的消息。

为什么单独一个模块：`chat/views/stream.py`（网页）和 `chat/a2a_views.py`（A2A）
都要读同一份「给模型看的历史」，逻辑必须只有一份。数据库里始终是完整原文，
这里负责把它投影成「模型这次能看到的视图」。

分工：
- 这一层管**持久化的摘要**（`ChatCompaction`）：只算一次，之后逐轮复用
- ``agent_engine/memory/context.py`` 管**每次请求的字符预算**：修剪 + 兜底裁剪

两者叠加，模型侧看到的永远是有界的，而数据库侧永远是完整的。
"""
import logging

from sqlalchemy import func, select

from agent_engine.memory.compaction import build_summary
from agent_engine.memory.context import MAX_HISTORY_CHARS, _text_length, keep_recent

from .db import session_scope
from .models import ChatCompaction, ChatMessage

logger = logging.getLogger(__name__)

# 压缩不是"刚好压到上限"，是"一路压到这里再停手"。
# 压到刚好等于上限的话，下一轮一涨就又超了，等于每轮都多花一次请求——
# 那是这套设计里最贵的错误。留出 8000 字符的上涨空间，大约 4~8 轮才压一次。
COMPACT_TO_CHARS = 12000


def load_for_model(session_id: str) -> list[dict]:
    """读该会话「要发给模型的历史」：最新摘要 + 它覆盖点之后的消息。

    没有任何压缩记录时，行为与直接读 ChatMessage 完全一致。
    """
    compaction = ChatCompaction.latest(session_id)
    rows = _rows(session_id, after=compaction.covers_until if compaction else None)
    payloads = [row.payload for row in rows]

    # DEBUG 级：只有条数不记内容（正文在数据库里，日志不带）
    logger.debug("历史读取: %d 条消息", len(payloads),
                 extra={"event": "history_loaded", "message_count": len(payloads),
                        "compacted": bool(compaction and compaction.summary)})

    if compaction and compaction.summary:
        return [{"role": "user", "content": compaction.summary}] + payloads
    return payloads


def maybe_compact(session_id: str, llm_config: dict | None = None):
    """超出预算就压缩一次，返回新建的 ``ChatCompaction``；没动就返回 None。

    只压**最老的一段**：最近的部分原样保留，所以模型仍在看真实原文。
    摘要要把上一版摘要一起读进去合并，否则压过两轮以后早期事实会丢。

    失败不影响对话：:func:`build_summary` 内部已经兜底到规则摘要。
    """
    compaction = ChatCompaction.latest(session_id)
    rows = _rows(session_id, after=compaction.covers_until if compaction else None)
    if not rows:
        return None

    summary_message = ([{"role": "user", "content": compaction.summary}]
                       if compaction and compaction.summary else [])
    visible = summary_message + [row.payload for row in rows]

    # 先看要不要压：没超过上限就不动，短会话一毛钱不花
    if sum(_text_length(message) for message in visible) <= MAX_HISTORY_CHARS:
        return None

    # 要压就压到位：一路收到 COMPACT_TO_CHARS，而不是刚好压回上限
    kept = keep_recent(visible, COMPACT_TO_CHARS)
    dropped = len(visible) - len(kept)
    covered = dropped - len(summary_message)       # 这次真正新压掉的消息条数
    if covered <= 0:
        return None                                # 没东西可压（已经压到底了）

    being_covered = rows[:covered]

    summary = build_summary(
        [row.payload for row in being_covered],
        llm_config,
        previous_summary=compaction.summary if compaction else "",
    )
    if not summary:
        return None

    with session_scope() as s:
        row = ChatCompaction(
            session_id=session_id,
            covers_until=being_covered[-1].id,
            summary=summary,
        )
        s.add(row)
        s.flush()  # id/created_at 落定；提交由 session_scope 收尾
        return row


def compaction_info(compaction) -> dict | None:
    """给前端的一条「压缩发生了」的说明（不落库、不进历史）。"""
    if compaction is None:
        return None
    with session_scope() as s:
        covered = s.scalar(
            select(func.count()).select_from(ChatMessage)
            .where(ChatMessage.session_id == compaction.session_id,
                   ChatMessage.id <= compaction.covers_until)) or 0
    return {
        "covered_messages": covered,
        "summary_chars": len(compaction.summary),
    }


def _rows(session_id: str, after: int | None = None):
    stmt = select(ChatMessage).where(ChatMessage.session_id == session_id)
    if after is not None:
        stmt = stmt.where(ChatMessage.id > after)
    stmt = stmt.order_by(ChatMessage.id)
    with session_scope() as s:
        return list(s.scalars(stmt))
