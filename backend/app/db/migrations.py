"""轻量列迁移（R1 实现，docs/DATA_MODEL.md §2 迁移机制）。

背景：项目无 alembic，init_engine 只 create_all —— 对**已存在**的表不会补列。
升级部署（如 v0.x → v1.0.1）时新列靠这里补齐。

约定：
- 只做"缺列则 ADD COLUMN"（全部可空/带默认，SQLite ADD COLUMN 即可），不改列删列；
- 幂等：已具备的列跳过，可重复调用；
- 存量数据兼容：新列为空时按旧行为处理（如 occluded 空=0、pose_class 空=不参与偏好）。
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Engine

import logging

log = logging.getLogger("sophos.migrations")

# 表 -> 新增列定义（与 models.py 保持一致；顺序即补列顺序）
NEW_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "video": [
        ("vcodec", "TEXT"),
        ("acodec", "TEXT"),
    ],
    "face": [
        ("pose_yaw", "REAL"),
        ("pose_pitch", "REAL"),
        ("pose_class", "TEXT"),
        ("occlusion_score", "REAL"),
        ("clip_female_prob", "REAL"),
        ("clip_profile_prob", "REAL"),
    ],
    "face_identity": [
        ("female_prob_mean", "REAL"),
        ("clip_female_mean", "REAL"),
        ("occluded", "INTEGER DEFAULT 0"),
        ("occluded_source", "TEXT"),
    ],
}


def run_migrations(engine: Engine) -> int:
    """补齐缺列，返回实际新增列数（0 = 已是最新）。"""
    added = 0
    with engine.begin() as conn:
        for table, columns in NEW_COLUMNS.items():
            existing = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
            if not existing:  # 表本身不存在（create_all 会建全新 schema）
                continue
            for col, ddl in columns:
                if col in existing:
                    continue
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
                added += 1
                log.info("migration: %s.%s added", table, col)
    return added
