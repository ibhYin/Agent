"""SQLAlchemy 接入：引擎、会话工厂、时间基元。

连接策略对应 Django 时代的线程局部语义：sqlite + NullPool，每次 checkout
都新建连接、用完即关，绝不跨线程共享连接（sqlite 写锁跨线程会撞
"database is locked"；后台线程的重试仍由调用方自己处理，见 a2a 视图）。

模型定义在 chat/models.py，全部映射 Django 迁移建出的既有表名，
现有 db.sqlite3 直接复用，零数据迁移。
"""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import NullPool

from glassbox.config import DB_PATH


def utcnow() -> datetime:
    """当前 UTC 时间（去掉时区信息）。

    Django USE_TZ=True 在 sqlite 里存的是 UTC 无时区字符串；新写入必须
    同为 UTC-naive，否则新旧数据的排序/比较会差一个时区（8 小时）——
    AgentRun.resumable_for 的 created_at 比较、会话列表排序都依赖这一点。
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


def make_engine(db_path: Path | str | None = None) -> Engine:
    """建一个引擎。测试传临时路径，应用用 glassbox.config.DB_PATH。"""
    path = Path(db_path) if db_path else DB_PATH
    # NullPool：连接不进池，checkout 即新建、release 即关闭。
    # 不加 check_same_thread=False——连接只在单线程内使用，跨线程共享
    # 应该直接报错暴露出来，而不是静默撞锁。
    return create_engine(f"sqlite:///{path}", poolclass=NullPool)


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db(target: Engine | None = None) -> None:
    """建表（已存在则跳过）。应用启动与测试建临时库都用它。"""
    Base.metadata.create_all(target if target is not None else engine)


@contextmanager
def session_scope(bind: Engine | None = None):
    """一个「用完即提交/回滚」的会话。模型类方法与视图的短事务都用它。

    expire_on_commit=False（SessionLocal 与这里一致）：会话关闭后对象的
    已加载属性仍可读——模型类方法返回的是脱离会话的只读实例。
    """
    session = (SessionLocal() if bind is None
               else SessionLocal(bind=bind))
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
