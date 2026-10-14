"""数据库空闲页维护。

VACUUM 会重写 SQLite 主文件并阻塞写入，因此只在后台任务完全空闲、
quick_check 通过且空闲页同时达到绝对值和比例阈值时执行。
"""
from __future__ import annotations

import logging
import os
import sqlite3
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import Job
from app.services import runtime_settings

log = logging.getLogger("sophos.maintenance")


def _database_path(session: Session) -> Path:
    url = session.get_bind().url
    return Path(url.database)


def _has_active_jobs(session: Session) -> bool:
    return bool(session.execute(select(func.count()).select_from(Job).where(
        Job.status.in_(("queued", "running", "paused")))).scalar_one())


def _stats(path: Path) -> dict:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
        freelist_count = int(
            connection.execute("PRAGMA freelist_count").fetchone()[0])
        quick_check = str(connection.execute("PRAGMA quick_check").fetchone()[0])
        return {
            "size": path.stat().st_size,
            "page_size": page_size,
            "page_count": page_count,
            "free_bytes": page_size * freelist_count,
            "quick_check": quick_check,
        }
    finally:
        connection.close()


def maybe_vacuum(session: Session) -> bool:
    """空闲且空闲页显著时收缩主数据库；返回是否执行。"""
    enabled = runtime_settings.get_value(session, "db_auto_vacuum_enabled")
    threshold_mb = runtime_settings.get_value(session, "db_free_threshold_mb")
    if not enabled or _has_active_jobs(session):
        return False
    session.expunge_all()
    session.close()
    path = _database_path(session)
    stats = _stats(path)
    threshold_bytes = threshold_mb * 1024 * 1024
    total_bytes = stats["page_size"] * stats["page_count"]
    if (stats["quick_check"] != "ok"
            or stats["free_bytes"] < threshold_bytes
            or total_bytes <= 0
            or stats["free_bytes"] / total_bytes < 0.10):
        return False
    session.commit()
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("VACUUM")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()
    session.connection()
    log.info("database vacuum: %.1f MiB -> %.1f MiB (free=%.1f MiB)",
             stats["size"] / 1024 ** 2, os.path.getsize(path) / 1024 ** 2,
             stats["free_bytes"] / 1024 ** 2)
    return True
