"""engine/session 管理（M2 实现）。

- init_engine(settings)：（重）建全局 engine + SessionLocal 并 create_all；
  应用 lifespan 与测试 fixture 均调用（幂等）。
- SQLite：check_same_thread=False（API 线程与 worker 线程共用）+ timeout=30（busy 等待）。
  不启用 WAL（X: 为 SMB 网络盘，见 db/models.py 注释）；
  不启用 PRAGMA foreign_keys（级联删除由应用层负责，见 ARCHITECTURE.md §3.1）。
"""
from __future__ import annotations

from typing import Iterator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db.migrations import run_migrations
from app.db.models import Base

_engine: Engine | None = None
SessionLocal: sessionmaker[Session] | None = None


def init_engine(settings: Settings) -> Engine:
    global _engine, SessionLocal
    db_path = settings.final_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if _engine is not None:
        _engine.dispose()
    _engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(_engine)
    run_migrations(_engine)  # R1：对已存在的表补新列（幂等）
    SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False, autoflush=False)
    return _engine


def get_engine() -> Engine | None:
    return _engine


def get_db() -> Iterator[Session]:
    if SessionLocal is None:
        raise RuntimeError("database not initialised (call init_engine first)")
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
