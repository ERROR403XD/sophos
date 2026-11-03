"""轻量列/索引迁移（R1 实现，docs/DATA_MODEL.md §2 迁移机制）。

背景：项目无 alembic，init_engine 只 create_all —— 对**已存在**的表不会补列。
升级部署（如 v0.x → v1.0.1）时新列靠这里补齐。

约定：
- 只做"缺列则 ADD COLUMN"（全部可空/带默认，SQLite ADD COLUMN 即可），不改列删列；
- R5 起兼管**缺失索引**补建（CREATE INDEX IF NOT EXISTS，幂等）——大规模库
  （数十万 face 行）的检索路径依赖复合索引，见 ADR-024；
- 幂等：已具备的列/索引跳过，可重复调用；
- 存量数据兼容：新列为空时按旧行为处理（如 occluded 空=0、pose_class 空=不参与偏好）。
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Engine

import logging

log = logging.getLogger("sophos.migrations")

# 表 -> 新增列定义（与 models.py 保持一致；顺序即补列顺序）
NEW_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "feature_cache_run": [
        ("input_manifest", "TEXT"),
        ("preprocess_version", "TEXT"),
    ],
    "identity_feature_cache": [
        ("input_revision", "TEXT"),
        ("crop_id", "INTEGER"),
        ("feature_hash", "TEXT"),
    ],
    "preference_update": [
        ("request_id", "TEXT"),
        ("activation_job_id", "INTEGER"),
    ],
    "face_score": [
        ("pers_run_id", "INTEGER"),
        ("pers_input_revision", "TEXT"),
    ],
    "identity_score_run": [
        ("input_revision", "TEXT"),
    ],
    "job": [
        ("detail", "TEXT"),
    ],
    "video": [
        ("vcodec", "TEXT"),
        ("acodec", "TEXT"),
        ("container", "TEXT"),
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
    "feedback_subject": [
        ("legacy_analysis_face_id", "INTEGER"),
    ],
    "feedback_event": [
        ("replaces_event_id", "INTEGER"),
        ("request_id", "TEXT"),
        ("exposure_id", "TEXT"),
    ],
    "shadow_observation": [
        ("source_frame_width", "INTEGER"),
        ("source_frame_height", "INTEGER"),
        ("asset_x1", "REAL"),
        ("asset_y1", "REAL"),
        ("asset_x2", "REAL"),
        ("asset_y2", "REAL"),
    ],
    "shadow_identity": [
        ("member_observation_ids", "TEXT"),
    ],
}

# R5（ADR-024）：旧库补建复合索引（新库由 models.py 的 __table_args__ / index=True
# 在 create_all 时直接创建）。守卫条件：表存在且所需列齐全（旧 schema 可能缺列）。
NEW_INDEXES: list[tuple[str, str, str, list[str]]] = [
    ("uq_preference_update_request_id",
     "CREATE UNIQUE INDEX IF NOT EXISTS uq_preference_update_request_id ON preference_update (request_id)",
     "preference_update", ["request_id"]),
    ("ix_feedback_event_exposure_id",
     "CREATE INDEX IF NOT EXISTS ix_feedback_event_exposure_id ON feedback_event (exposure_id)",
     "feedback_event", ["exposure_id"]),
    ("uq_feedback_event_request_id",
     "CREATE UNIQUE INDEX IF NOT EXISTS uq_feedback_event_request_id ON feedback_event (request_id)",
     "feedback_event", ["request_id"]),
    # (索引名, DDL, 表, 所需列) —— 同帧共现 pair 计算（pairs._cooccur_pairs）
    ("ix_face_video_ts",
     "CREATE INDEX IF NOT EXISTS ix_face_video_ts ON face (video_id, timestamp_sec)",
     "face", ["video_id", "timestamp_sec"]),
    # 已评分过滤（faces API unrated NOT EXISTS）
    ("ix_user_rating_identity_id",
     "CREATE INDEX IF NOT EXISTS ix_user_rating_identity_id "
     "ON user_rating (identity_id)",
     "user_rating", ["identity_id"]),
    # 评分页批量取“每个 identity 最新一条”：identity,id 让排序免临时 B-tree，
    # NOT EXISTS unrated 仍可沿用前缀。
    ("ix_user_rating_identity_id_id",
     "CREATE INDEX IF NOT EXISTS ix_user_rating_identity_id_id "
     "ON user_rating (identity_id, id)",
     "user_rating", ["identity_id", "id"]),
    # 已对比对 OR 检查：现有单列索引在 OR 两方向下均退回 winner 单列扫描。
    ("ix_pair_comparison_winner_loser",
     "CREATE INDEX IF NOT EXISTS ix_pair_comparison_winner_loser "
     "ON pair_comparison (winner_identity_id, loser_identity_id)",
     "pair_comparison", ["winner_identity_id", "loser_identity_id"]),
    # pair 轻量抽样只需 id/video_id：覆盖索引避免读取 mean_embedding 等宽行。
    ("ix_face_identity_id_video_id",
     "CREATE INDEX IF NOT EXISTS ix_face_identity_id_video_id "
     "ON face_identity (id, video_id)",
     "face_identity", ["id", "video_id"]),
]


def run_migrations(engine: Engine) -> int:
    """补齐缺列/缺索引，返回实际变更数（0 = 已是最新）。"""
    changed = 0
    with engine.begin() as conn:
        for table, columns in NEW_COLUMNS.items():
            existing = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
            if not existing:
                # 表本身不存在（create_all 会建全新 schema）
                continue
            for col, ddl in columns:
                if col in existing:
                    continue
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
                changed += 1
                log.info("migration: %s.%s added", table, col)
        tables = {row[0] for row in conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table'"))}
        for name, ddl, table, required_cols in NEW_INDEXES:
            if table not in tables:
                continue
            cols = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
            if not set(required_cols) <= cols:
                continue  # 旧 schema 缺所需列：留给列迁移完成后的下一轮
            have = conn.execute(
                text("SELECT 1 FROM sqlite_master WHERE type='index' AND name=:n"),
                {"n": name}).scalar_one_or_none()
            if have:
                continue
            conn.execute(text(ddl))
            changed += 1
            log.info("migration: index %s created", name)
    return changed


def ensure_s1_foundation(engine: Engine, *, base_path=None) -> dict:
    """创建 S1 事件表并幂等回填 legacy 反馈映射。

    base_path 为 data 根目录；仅当缩略图存在时计算 SHA-256。缺失资产创建
    stimulus_unavailable 记录，不猜造内容哈希，也不删除旧反馈。
    """
    import hashlib
    import json
    from pathlib import Path
    from sqlalchemy import select, update
    from sqlalchemy.orm import Session

    from app.db.models import (AnalysisFace, Base, Face, FaceIdentity,
                               MediaSource, PairComparison, SourceRevision,
                               FeedbackEvent, FeedbackSubject,
                               StimulusRevision, UserRating, Video)

    Base.metadata.create_all(
        engine,
        tables=[MediaSource.__table__, SourceRevision.__table__,
                FeedbackSubject.__table__, StimulusRevision.__table__,
                FeedbackEvent.__table__])
    report = {"media_sources": 0, "source_revisions": 0, "subjects": 0,
              "stimuli": 0, "events": 0, "unavailable_stimuli": 0}
    data_root = Path(base_path) if base_path else None
    thumbs_root = data_root / "thumbs" if data_root else None

    def sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    with Session(engine) as session:
        analysis_faces = {
            face.id: face for face in session.execute(
                select(AnalysisFace).order_by(AnalysisFace.id)).scalars()}
        for video in session.execute(select(Video).order_by(Video.id)).scalars():
            source = session.execute(select(MediaSource).where(
                MediaSource.legacy_video_id == video.id)).scalar_one_or_none()
            if source is None:
                source = MediaSource(
                    source_type="video", legacy_video_id=video.id,
                    location=video.path)
                session.add(source)
                session.flush()
                report["media_sources"] += 1
            from app.services.source_revisions import ensure_video_revision
            previous_count = session.query(SourceRevision).filter_by(media_source_id=source.id).count()
            ensure_video_revision(session, video)
            report["source_revisions"] += (
                session.query(SourceRevision).filter_by(media_source_id=source.id).count() - previous_count)
            for identity_id in session.execute(select(FaceIdentity.id).where(
                    FaceIdentity.video_id == video.id).order_by(FaceIdentity.id)).scalars():
                if session.execute(select(FeedbackSubject.id).where(
                        FeedbackSubject.legacy_identity_id == identity_id)).scalar_one_or_none() is not None:
                    continue
                session.add(FeedbackSubject(
                    subject_type="video_identity", media_source_id=source.id,
                    legacy_identity_id=identity_id))
                report["subjects"] += 1
        session.commit()

        subjects = {
            row[0]: row[1] for row in session.execute(
                select(FeedbackSubject.legacy_identity_id, FeedbackSubject.id)
                .order_by(FeedbackSubject.id))
            if row[0] is not None
        }
        analysis_subjects = {}
        for face in session.execute(select(AnalysisFace).order_by(AnalysisFace.id)).scalars():
            subject = session.execute(select(FeedbackSubject).where(
                FeedbackSubject.subject_type == "analysis_face",
                FeedbackSubject.legacy_analysis_face_id == face.id)).scalar_one_or_none()
            orphan = session.execute(select(FeedbackSubject).where(
                FeedbackSubject.subject_type == "analysis_face_unresolved")).scalar_one_or_none()
            if subject is None and orphan is not None:
                orphan.subject_type = "analysis_face"
                orphan.legacy_analysis_face_id = face.id
                subject = orphan
                analysis_subjects[face.id] = subject.id
            if subject is None:
                subject = FeedbackSubject(
                    subject_type="analysis_face",
                    legacy_analysis_face_id=face.id)
                session.add(subject)
                session.flush()
                report["subjects"] += 1
            analysis_subjects[face.id] = subject.id

        def ensure_analysis_stimulus(face: AnalysisFace) -> int | None:
            subject_id = analysis_subjects.get(face.id)
            if subject_id is None:
                return None
            thumb_rel = f"analyze/{face.token}/face_{face.face_index}.jpg"
            thumb_path = (data_root / thumb_rel) if data_root else None
            content_hash = (sha256_file(thumb_path)
                            if thumb_path and thumb_path.is_file()
                            else "stimulus_unavailable")
            stimulus = session.execute(select(StimulusRevision).where(
                StimulusRevision.subject_id == subject_id,
                StimulusRevision.content_hash == content_hash)).scalar_one_or_none()
            if stimulus is None:
                available = 0 if content_hash == "stimulus_unavailable" else 1
                stimulus = StimulusRevision(
                    subject_id=subject_id, content_hash=content_hash,
                    asset_location=thumb_rel,
                    generation_rule="legacy_analysis_thumbnail_v1",
                    available=available)
                session.add(stimulus)
                session.flush()
                report["stimuli"] += 1
                if not available:
                    report["unavailable_stimuli"] += 1
            return stimulus.id

        def ensure_stimulus(identity_id: int) -> int:
            identity = session.get(FaceIdentity, identity_id)
            rep = session.get(Face, identity.rep_face_id) if identity and identity.rep_face_id else None
            if rep is not None and rep.thumb_path:
                thumb_rel = rep.thumb_path
            else:
                thumb_rel = f"{identity_id // 1000:03d}/{identity_id}.jpg"
            thumb_path = (thumbs_root / thumb_rel) if thumbs_root else None
            content_hash = (sha256_file(thumb_path)
                            if thumb_path and thumb_path.is_file()
                            else "stimulus_unavailable")
            subject_id = subjects[identity_id]
            stimulus = session.execute(select(StimulusRevision).where(
                StimulusRevision.subject_id == subject_id,
                StimulusRevision.content_hash == content_hash)).scalar_one_or_none()
            if stimulus is None:
                available = 0 if content_hash == "stimulus_unavailable" else 1
                stimulus = StimulusRevision(
                    subject_id=subject_id, content_hash=content_hash,
                    asset_location=thumb_rel, generation_rule="legacy_representative_thumbnail_v1",
                    available=available)
                session.add(stimulus)
                session.flush()
                report["stimuli"] += 1
                if not available:
                    report["unavailable_stimuli"] += 1
            return stimulus.id

        stimuli = {identity_id: ensure_stimulus(identity_id)
                   for identity_id in subjects}

        for rating in session.execute(select(UserRating).order_by(UserRating.id)).scalars():
            if session.execute(select(FeedbackEvent.id).where(
                    FeedbackEvent.legacy_rating_id == rating.id)).scalar_one_or_none() is not None:
                continue
            if rating.identity_id < 0:
                subject_id = analysis_subjects.get(-rating.identity_id)
                if subject_id is None:
                    orphan = FeedbackSubject(
                        subject_type="analysis_face_unresolved",
                        legacy_analysis_face_id=-rating.identity_id)
                    session.add(orphan)
                    session.flush()
                    subject_id = orphan.id
                    report["subjects"] += 1
                face = analysis_faces.get(-rating.identity_id)
                stimulus_id = (ensure_analysis_stimulus(face)
                               if face is not None else None)
                if face is None:
                    stimulus = session.execute(select(StimulusRevision).where(
                        StimulusRevision.subject_id == subject_id,
                        StimulusRevision.content_hash == "stimulus_unavailable")
                    ).scalar_one_or_none()
                    if stimulus is None:
                        stimulus = StimulusRevision(
                            subject_id=subject_id,
                            content_hash="stimulus_unavailable",
                            asset_location=None,
                            generation_rule="legacy_analysis_thumbnail_v1",
                            available=0)
                        session.add(stimulus)
                        session.flush()
                        report["stimuli"] += 1
                        report["unavailable_stimuli"] += 1
                    stimulus_id = stimulus.id
                session.add(FeedbackEvent(
                    event_type=rating.rating_type,
                    event_value=rating.rating_value,
                    subject_id=subject_id, stimulus_id=stimulus_id,
                    legacy_rating_id=rating.id,
                    source="legacy-analysis", created_at=rating.created_at))
                report["events"] += 1
                continue
            session.add(FeedbackEvent(
                event_type=rating.rating_type, event_value=rating.rating_value,
                subject_id=subjects.get(rating.identity_id),
                stimulus_id=stimuli.get(rating.identity_id),
                legacy_rating_id=rating.id, source="legacy",
                created_at=rating.created_at))
            report["events"] += 1

        for pair in session.execute(select(PairComparison).order_by(PairComparison.id)).scalars():
            if session.execute(select(FeedbackEvent.id).where(
                    FeedbackEvent.legacy_pair_id == pair.id)).scalar_one_or_none() is not None:
                continue
            session.add(FeedbackEvent(
                event_type="pair", event_value="prefer",
                subject_id=subjects.get(pair.winner_identity_id),
                stimulus_id=stimuli.get(pair.winner_identity_id),
                other_subject_id=subjects.get(pair.loser_identity_id),
                other_stimulus_id=stimuli.get(pair.loser_identity_id),
                legacy_pair_id=pair.id, source="legacy",
                created_at=pair.created_at))
            report["events"] += 1

        for event in session.execute(
                select(FeedbackEvent).where(
                    FeedbackEvent.legacy_rating_id.is_not(None),
                    FeedbackEvent.subject_id.is_not(None),
                    FeedbackEvent.source == "legacy-analysis")).scalars():
            subject = session.get(FeedbackSubject, event.subject_id)
            if (subject is None or subject.subject_type != "analysis_face"
                    or subject.legacy_analysis_face_id is None):
                continue
            face = analysis_faces.get(subject.legacy_analysis_face_id)
            if face is not None:
                event.stimulus_id = ensure_analysis_stimulus(face)
        session.commit()
    return report
