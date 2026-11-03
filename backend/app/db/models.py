"""SQLAlchemy 2.0 模型 —— 与 docs/DATA_MODEL.md 一一对应（M2 建齐九张表）。

注意：
- SQLite 默认不启用外键强制（PRAGMA foreign_keys=OFF），级联删除由应用层负责
  （见 docs/ARCHITECTURE.md §3.1 幂等设计）；表定义中的 ForeignKey 用于文档化与未来迁移。
- face.identity_id ↔ face_identity.rep_face_id 构成循环引用，为避免建表顺序问题，
  这两列用普通 Integer 表示逻辑外键（已加注释标明）。
- 项目可能位于 SMB 网络盘（实测 X: → \\\\192.168.50.100\\CODE），WAL 依赖共享内存不可靠，
  故保持默认 DELETE 日志模式，仅设置 busy timeout（见 session.py）。
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import BLOB, Float, ForeignKey, Index, Integer, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> str:
    # R12：微秒精度。撤销"最近一次评分/对比"需跨表比较 created_at 先后——
    # 秒精度下同一秒内的两个动作无法排序。ISO 文本字典序=时间序，
    # 与旧数据（秒精度）混存仍保持正确排序（同秒内 ".fraction" > "+"）。
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class Base(DeclarativeBase):
    pass


class Video(Base):
    __tablename__ = "video"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    path: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    dir_path: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    mtime: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending", index=True)
    status_msg: Mapped[str | None] = mapped_column(Text)
    duration_sec: Mapped[float | None] = mapped_column(Float)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    identity_count: Mapped[int | None] = mapped_column(Integer)
    # R1(P4)：扫描期 ffprobe 探测的编码（h264/hevc/...），决定播放分档；探测失败留空播放期再试
    vcodec: Mapped[str | None] = mapped_column(Text)
    acodec: Mapped[str | None] = mapped_column(Text)
    # R9（ADR-030）：文件头嗅探的实测容器（mp4/matroska/mpegts/...）。扩展名会骗人
    #（实测 ".mp4" 实为 MPEG-TS），播放分档以实测容器为准；留空=未知（回退扩展名）
    container: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)
    updated_at: Mapped[str] = mapped_column(Text, default=utcnow, onupdate=utcnow)


class Face(Base):
    __tablename__ = "face"
    # R5（ADR-024）：同帧共现 pair 计算（video_id + timestamp 滑窗）的复合索引；
    # 旧库由 migrations.run_migrations 兜底补建
    __table_args__ = (Index("ix_face_video_ts", "video_id", "timestamp_sec"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[int] = mapped_column(ForeignKey("video.id"), nullable=False, index=True)
    identity_id: Mapped[int | None] = mapped_column(Integer, index=True)  # 逻辑外键 -> face_identity.id
    timestamp_sec: Mapped[float | None] = mapped_column(Float)
    thumb_path: Mapped[str | None] = mapped_column(Text)
    bbox_x1: Mapped[float | None] = mapped_column(Float)
    bbox_y1: Mapped[float | None] = mapped_column(Float)
    bbox_x2: Mapped[float | None] = mapped_column(Float)
    bbox_y2: Mapped[float | None] = mapped_column(Float)
    det_score: Mapped[float | None] = mapped_column(Float)
    quality_score: Mapped[float | None] = mapped_column(Float)
    female_prob: Mapped[float | None] = mapped_column(Float)  # R1(P1)：降级为样本级记录值，identity 级裁决见 face_identity.female_prob_mean
    pose_yaw: Mapped[float | None] = mapped_column(Float)    # R1(P2)：5 点启发式姿态（度）；存量行为空 = 不参与偏好
    pose_pitch: Mapped[float | None] = mapped_column(Float)
    pose_class: Mapped[str | None] = mapped_column(Text)      # frontal|near|side
    occlusion_score: Mapped[float | None] = mapped_column(Float)  # R1(P2)：0-1 启发式遮挡提示（下半区低纹理）
    clip_female_prob: Mapped[float | None] = mapped_column(Float)  # R2：CLIP 女性 0-1（缺模型/旧行为空）
    clip_profile_prob: Mapped[float | None] = mapped_column(Float)  # R2：CLIP 侧脸 0-1
    embedding: Mapped[bytes | None] = mapped_column(BLOB)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class FaceIdentity(Base):
    __tablename__ = "face_identity"
    __table_args__ = (
        Index("ix_face_identity_id_video_id", "id", "video_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[int] = mapped_column(ForeignKey("video.id"), nullable=False, index=True)
    rep_face_id: Mapped[int | None] = mapped_column(Integer)  # 逻辑外键 -> face.id
    mean_embedding: Mapped[bytes | None] = mapped_column(BLOB)
    n_samples: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    female_prob_mean: Mapped[float | None] = mapped_column(Float)  # R1(P1)：组内样本 female_prob 均值（identity 级裁决依据）
    clip_female_mean: Mapped[float | None] = mapped_column(Float)  # R2：组内 CLIP 女性均值（一致同意门控第二票）
    occluded: Mapped[int] = mapped_column(Integer, default=0)      # R1(P2)：0/1 遮挡标记（库内保留，仅影响训练）
    occluded_source: Mapped[str | None] = mapped_column(Text)      # auto|manual（manual 覆盖 auto）
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)
    updated_at: Mapped[str] = mapped_column(Text, default=utcnow, onupdate=utcnow)


class FaceScore(Base):
    __tablename__ = "face_score"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    identity_id: Mapped[int] = mapped_column(
        ForeignKey("face_identity.id"), nullable=False, unique=True, index=True
    )
    base_score: Mapped[float | None] = mapped_column(Float)
    base_model_version: Mapped[str | None] = mapped_column(Text)
    personalized_score: Mapped[float | None] = mapped_column(Float)
    pers_model_version: Mapped[str | None] = mapped_column(Text)
    pers_run_id: Mapped[int | None] = mapped_column(Integer)
    pers_input_revision: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text, default=utcnow, onupdate=utcnow)


class UserRating(Base):
    __tablename__ = "user_rating"
    __table_args__ = (
        Index("ix_user_rating_identity_id_id", "identity_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    identity_id: Mapped[int] = mapped_column(ForeignKey("face_identity.id"), nullable=False, index=True)
    rating_type: Mapped[str] = mapped_column(Text, nullable=False)   # score | thumbs
    rating_value: Mapped[str] = mapped_column(Text, nullable=False)  # "1".."10" | "up"/"down"
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class PairComparison(Base):
    """两两对比结果（ADR-013）：用户在 A/B 中选择更好的一张。"""

    __tablename__ = "pair_comparison"
    __table_args__ = (
        Index("ix_pair_comparison_winner_loser",
              "winner_identity_id", "loser_identity_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    winner_identity_id: Mapped[int] = mapped_column(
        ForeignKey("face_identity.id"), nullable=False, index=True
    )
    loser_identity_id: Mapped[int] = mapped_column(
        ForeignKey("face_identity.id"), nullable=False, index=True
    )
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class MediaSource(Base):
    """S1：反馈主对象对应的媒体来源登记；当前先映射现有 Video 行。"""

    __tablename__ = "media_source"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_type: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    legacy_video_id: Mapped[int | None] = mapped_column(Integer, unique=True)
    location: Mapped[str] = mapped_column(Text, nullable=False)
    available: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class SourceRevision(Base):
    """S1：媒体内容 revision；legacy 指纹含 size/duration/编码，不伪造内容哈希。"""

    __tablename__ = "source_revision"
    __table_args__ = (
        Index("ix_source_revision_source_current", "media_source_id", "is_current"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    media_source_id: Mapped[int] = mapped_column(
        ForeignKey("media_source.id"), nullable=False)
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    technical_json: Mapped[str] = mapped_column(Text, nullable=False)
    previous_revision_id: Mapped[int | None] = mapped_column(Integer)
    is_current: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class IdentityLineage(Base):
    """S1：旧/新 identity 关系；只记录证据，不授权标签自动广播。"""

    __tablename__ = "identity_lineage"
    __table_args__ = (
        Index("ix_identity_lineage_new_relation", "new_identity_id", "relation"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    old_identity_id: Mapped[int] = mapped_column(Integer, nullable=False)
    new_identity_id: Mapped[int] = mapped_column(Integer, nullable=False)
    relation: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_json: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class ExtractionRun(Base):
    """S2：不可变 shadow 提取 generation；不替代现行主面容结果。"""

    __tablename__ = "extraction_run"
    __table_args__ = (
        Index("ix_extraction_run_source_status", "source_revision_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_revision_id: Mapped[int] = mapped_column(
        ForeignKey("source_revision.id"), nullable=False)
    legacy_video_id: Mapped[int] = mapped_column(
        ForeignKey("video.id"), nullable=False, index=True)
    config_hash: Mapped[str] = mapped_column(Text, nullable=False)
    config_json: Mapped[str] = mapped_column(Text, nullable=False)
    model_manifest: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="building", index=True)
    checkpoint_json: Mapped[str | None] = mapped_column(Text)
    result_summary: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)
    updated_at: Mapped[str] = mapped_column(Text, default=utcnow, onupdate=utcnow)


class ShadowObservation(Base):
    """S2：shadow 检测观察；只存稳定指标与受保护展示资产。"""

    __tablename__ = "shadow_observation"
    __table_args__ = (
        Index("ix_shadow_observation_run_time", "run_id", "timestamp_sec"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("extraction_run.id"), nullable=False, index=True)
    timestamp_sec: Mapped[float] = mapped_column(Float, nullable=False)
    bbox_x1: Mapped[float] = mapped_column(Float, nullable=False)
    bbox_y1: Mapped[float] = mapped_column(Float, nullable=False)
    bbox_x2: Mapped[float] = mapped_column(Float, nullable=False)
    bbox_y2: Mapped[float] = mapped_column(Float, nullable=False)
    det_score: Mapped[float] = mapped_column(Float, nullable=False)
    quality_score: Mapped[float | None] = mapped_column(Float)
    pose_yaw: Mapped[float | None] = mapped_column(Float)
    pose_pitch: Mapped[float | None] = mapped_column(Float)
    pose_class: Mapped[str | None] = mapped_column(Text)
    occlusion_score: Mapped[float | None] = mapped_column(Float)
    clip_profile_prob: Mapped[float | None] = mapped_column(Float)
    embedding: Mapped[bytes | None] = mapped_column(BLOB)
    thumb_path: Mapped[str | None] = mapped_column(Text)
    crop_hash: Mapped[str | None] = mapped_column(Text)
    source_asset_hash: Mapped[str | None] = mapped_column(Text)
    source_frame_width: Mapped[int | None] = mapped_column(Integer)
    source_frame_height: Mapped[int | None] = mapped_column(Integer)
    asset_x1: Mapped[float | None] = mapped_column(Float)
    asset_y1: Mapped[float | None] = mapped_column(Float)
    asset_x2: Mapped[float | None] = mapped_column(Float)
    asset_y2: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class ShadowIdentity(Base):
    """S2：shadow 视频内身份组；仅用于对照，不进入现行评分。"""

    __tablename__ = "shadow_identity"
    __table_args__ = (
        Index("ix_shadow_identity_run", "run_id", "rank"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("extraction_run.id"), nullable=False, index=True)
    n_samples: Mapped[int] = mapped_column(Integer, nullable=False)
    rep_observation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    mean_embedding: Mapped[bytes | None] = mapped_column(BLOB)
    member_observation_ids: Mapped[str | None] = mapped_column(Text)
    quality_status: Mapped[str] = mapped_column(Text, nullable=False)
    rank: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class ShadowScoreRun(Base):
    """S3：shadow 多帧基础评分与输入/模型 manifest 快照。"""

    __tablename__ = "shadow_score_run"
    __table_args__ = (
        Index("ix_shadow_score_run_input_model", "extraction_run_id", "model_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    extraction_run_id: Mapped[int] = mapped_column(
        ForeignKey("extraction_run.id"), nullable=False, index=True)
    model_version: Mapped[str] = mapped_column(Text, nullable=False)
    model_hash: Mapped[str] = mapped_column(Text, nullable=False)
    input_revision: Mapped[str] = mapped_column(Text, nullable=False)
    feature_schema: Mapped[str] = mapped_column(Text, nullable=False)
    aggregation_version: Mapped[str] = mapped_column(Text, nullable=False)
    manifest: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="building", index=True)
    result_summary: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)
    updated_at: Mapped[str] = mapped_column(Text, default=utcnow, onupdate=utcnow)


class ShadowObservationScore(Base):
    """S3：一次 shadow 观察的 SCUT 原始/映射分缓存。"""

    __tablename__ = "shadow_observation_score"
    __table_args__ = (
        Index("ix_shadow_observation_score_run_obs", "run_id", "observation_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("shadow_score_run.id"), nullable=False, index=True)
    observation_id: Mapped[int] = mapped_column(
        ForeignKey("shadow_observation.id"), nullable=False)
    raw_score: Mapped[float] = mapped_column(Float, nullable=False)
    score: Mapped[float] = mapped_column(Float, nullable=False)
    crop_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class ShadowIdentityScore(Base):
    """S3：shadow identity 的多帧聚合基础分；仅供候选评估。"""

    __tablename__ = "shadow_identity_score"
    __table_args__ = (
        Index("ix_shadow_identity_score_run_identity", "run_id", "identity_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("shadow_score_run.id"), nullable=False, index=True)
    identity_id: Mapped[int] = mapped_column(
        ForeignKey("shadow_identity.id"), nullable=False)
    raw_score: Mapped[float] = mapped_column(Float, nullable=False)
    score: Mapped[float] = mapped_column(Float, nullable=False)
    observation_count: Mapped[int] = mapped_column(Integer, nullable=False)
    score_spread: Mapped[float] = mapped_column(Float, nullable=False)
    detail_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class FeedbackSubject(Base):
    """S1：显式反馈对象，替代负 ID 隐式类型；legacy 先映射 video identity。"""

    __tablename__ = "feedback_subject"
    __table_args__ = (
        Index("ix_feedback_subject_type_legacy", "subject_type", "legacy_identity_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subject_type: Mapped[str] = mapped_column(Text, nullable=False)
    media_source_id: Mapped[int | None] = mapped_column(Integer)
    legacy_identity_id: Mapped[int | None] = mapped_column(Integer, unique=True)
    legacy_analysis_face_id: Mapped[int | None] = mapped_column(Integer, unique=True)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class StimulusRevision(Base):
    """S1：反馈发生时展示给用户的不可变刺激物。"""

    __tablename__ = "stimulus_revision"
    __table_args__ = (
        Index("ix_stimulus_subject_hash", "subject_id", "content_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subject_id: Mapped[int] = mapped_column(
        ForeignKey("feedback_subject.id"), nullable=False)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    asset_location: Mapped[str | None] = mapped_column(Text)
    generation_rule: Mapped[str] = mapped_column(Text, nullable=False)
    available: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class FeedbackEvent(Base):
    """S1：score/thumbs/pair 的不可变事件层；legacy 表仍是当前读写通道。"""

    __tablename__ = "feedback_event"
    __table_args__ = (
        Index("uq_feedback_event_request_id", "request_id", unique=True),
        Index("ix_feedback_event_exposure_id", "exposure_id"),
        Index("ix_feedback_event_subject_type", "subject_id", "event_type"),
        Index("ix_feedback_event_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[str | None] = mapped_column(Text)
    exposure_id: Mapped[str | None] = mapped_column(Text)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    event_value: Mapped[str] = mapped_column(Text, nullable=False)
    subject_id: Mapped[int | None] = mapped_column(Integer)
    stimulus_id: Mapped[int | None] = mapped_column(Integer)
    other_subject_id: Mapped[int | None] = mapped_column(Integer)
    other_stimulus_id: Mapped[int | None] = mapped_column(Integer)
    legacy_rating_id: Mapped[int | None] = mapped_column(Integer, unique=True)
    legacy_pair_id: Mapped[int | None] = mapped_column(Integer, unique=True)
    replaces_event_id: Mapped[int | None] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(Text, nullable=False, default="legacy")
    created_at: Mapped[str] = mapped_column(Text, nullable=False)


class PreferenceGroup(Base):
    __tablename__ = "preference_group"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    origin: Mapped[str] = mapped_column(Text, nullable=False)
    parent_id: Mapped[int | None] = mapped_column(Integer)
    quarantined: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class PreferenceVideoGroup(Base):
    __tablename__ = "preference_video_group"

    video_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("preference_group.id"), nullable=False, index=True)


class PreferenceObservation(Base):
    __tablename__ = "preference_observation"

    identity_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    embedding_hash: Mapped[str] = mapped_column(Text, primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("preference_group.id"), nullable=False, index=True)
    embedding: Mapped[bytes | None] = mapped_column(BLOB)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class PreferenceExposure(Base):
    __tablename__ = "preference_exposure"
    __table_args__ = (
        Index("ix_preference_exposure_left", "left_identity_id"),
        Index("ix_preference_exposure_right", "right_identity_id"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    left_identity_id: Mapped[int] = mapped_column(Integer, nullable=False)
    right_identity_id: Mapped[int | None] = mapped_column(Integer)
    left_group_id: Mapped[int] = mapped_column(Integer, nullable=False)
    right_group_id: Mapped[int | None] = mapped_column(Integer)
    left_stimulus_id: Mapped[int] = mapped_column(Integer, nullable=False)
    right_stimulus_id: Mapped[int | None] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    score_exposure: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    answer: Mapped[str | None] = mapped_column(Text)
    response_json: Mapped[str | None] = mapped_column(Text)
    undone_at: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)
    answered_at: Mapped[str | None] = mapped_column(Text)


class PreferenceUpdate(Base):
    __tablename__ = "preference_update"
    __table_args__ = (Index("uq_preference_update_request_id", "request_id", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[str | None] = mapped_column(Text)
    job_id: Mapped[int | None] = mapped_column(Integer)
    activation_job_id: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="queued")
    candidate_version: Mapped[str | None] = mapped_column(Text)
    candidate_hash: Mapped[str | None] = mapped_column(Text, index=True)
    baseline_version: Mapped[str | None] = mapped_column(Text)
    baseline_hash: Mapped[str | None] = mapped_column(Text)
    baseline_run_id: Mapped[int | None] = mapped_column(Integer)
    training_manifest: Mapped[str | None] = mapped_column(Text)
    test_manifest: Mapped[str | None] = mapped_column(Text)
    test_input: Mapped[str | None] = mapped_column(Text)
    report: Mapped[str | None] = mapped_column(Text)
    evaluation_run_id: Mapped[int | None] = mapped_column(Integer)
    published_run_id: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    tested_at: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)
    completed_at: Mapped[str | None] = mapped_column(Text)


class PreferenceTestUse(Base):
    __tablename__ = "preference_test_use"

    group_id: Mapped[int] = mapped_column(ForeignKey("preference_group.id"), primary_key=True)
    update_id: Mapped[int] = mapped_column(ForeignKey("preference_update.id"), nullable=False, index=True)
    candidate_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class BlindAnnotationSession(Base):
    """S4：独立偏好评估标注批次；不进入普通训练反馈通道。"""

    __tablename__ = "blind_annotation_session"
    __table_args__ = (
        Index("ix_blind_annotation_session_status", "status", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy: Mapped[str] = mapped_column(Text, nullable=False)
    requested_pairs: Mapped[int] = mapped_column(Integer, nullable=False)
    manifest: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="active")
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)
    updated_at: Mapped[str] = mapped_column(Text, default=utcnow, onupdate=utcnow)


class BlindAnnotationPair(Base):
    """S4：一次盲 A/B 展示及唯一答案；left/right 是实际展示顺序。"""

    __tablename__ = "blind_annotation_pair"
    __table_args__ = (
        UniqueConstraint("session_id", "low_identity_id", "high_identity_id",
                         name="uq_blind_annotation_pair_identity"),
        Index("ix_blind_annotation_pair_session_status", "session_id", "status", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("blind_annotation_session.id"), nullable=False, index=True)
    left_identity_id: Mapped[int] = mapped_column(
        ForeignKey("face_identity.id"), nullable=False)
    right_identity_id: Mapped[int] = mapped_column(
        ForeignKey("face_identity.id"), nullable=False)
    low_identity_id: Mapped[int] = mapped_column(Integer, nullable=False)
    high_identity_id: Mapped[int] = mapped_column(Integer, nullable=False)
    left_stimulus_id: Mapped[int | None] = mapped_column(
        ForeignKey("stimulus_revision.id"))
    right_stimulus_id: Mapped[int | None] = mapped_column(
        ForeignKey("stimulus_revision.id"))
    left_asset_version: Mapped[str | None] = mapped_column(Text)
    right_asset_version: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    answer: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)
    answered_at: Mapped[str | None] = mapped_column(Text)


class PreferenceEvaluationRun(Base):
    """S4：独立偏好评估快照；只保存聚合指标，不回流训练。"""

    __tablename__ = "preference_evaluation_run"
    __table_args__ = (
        Index("ix_preference_evaluation_run_status", "status", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    evaluation_version: Mapped[str] = mapped_column(Text, nullable=False)
    model_version: Mapped[str] = mapped_column(Text, nullable=False)
    model_hash: Mapped[str] = mapped_column(Text, nullable=False)
    pair_cutoff_id: Mapped[int] = mapped_column(Integer, nullable=False)
    input_revision: Mapped[str] = mapped_column(Text, nullable=False)
    manifest: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="ready")
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class PreferenceEvaluationResult(Base):
    """S4：单个实验的独立 pair 聚合结果。"""

    __tablename__ = "preference_evaluation_result"
    __table_args__ = (
        UniqueConstraint("run_id", "experiment",
                         name="uq_preference_evaluation_run_experiment"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("preference_evaluation_run.id"), nullable=False, index=True)
    experiment: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    pair_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    correct_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    missing_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    accuracy: Mapped[float | None] = mapped_column(Float)
    ci_low: Mapped[float | None] = mapped_column(Float)
    ci_high: Mapped[float | None] = mapped_column(Float)
    detail: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class ScoringCrop(Base):
    """不可变评分观察；逻辑对象编号允许保留重处理前的来源记录。"""

    __tablename__ = "scoring_crop"
    __table_args__ = (
        UniqueConstraint("object_revision", "pixel_hash", "source_kind",
                         name="uq_scoring_crop_object_pixels_source"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    identity_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    face_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    video_id: Mapped[int] = mapped_column(Integer, nullable=False)
    object_revision: Mapped[str] = mapped_column(Text, nullable=False)
    source_kind: Mapped[str] = mapped_column(Text, nullable=False)
    crop_version: Mapped[str] = mapped_column(Text, nullable=False)
    source_metadata: Mapped[str] = mapped_column(Text, nullable=False)
    pixel_hash: Mapped[str] = mapped_column(Text, nullable=False)
    file_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class FeatureCacheRun(Base):
    """S4：SCUT penultimate 特征缓存；与基础分数离开运行耦合。"""

    __tablename__ = "feature_cache_run"
    __table_args__ = (
        Index("ix_feature_cache_run_status", "status", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    model_version: Mapped[str] = mapped_column(Text, nullable=False)
    model_hash: Mapped[str] = mapped_column(Text, nullable=False)
    feature_schema: Mapped[str] = mapped_column(Text, nullable=False)
    input_revision: Mapped[str] = mapped_column(Text, nullable=False)
    input_manifest: Mapped[str | None] = mapped_column(Text)
    preprocess_version: Mapped[str | None] = mapped_column(Text)
    expected_identities: Mapped[int] = mapped_column(Integer, nullable=False)
    cached_identities: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="building")
    result_summary: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)
    updated_at: Mapped[str] = mapped_column(Text, default=utcnow, onupdate=utcnow)


class IdentityFeatureCache(Base):
    """S4：identity 代表图的 512 维 SCUT penultimate 特征。"""

    __tablename__ = "identity_feature_cache"
    __table_args__ = (
        UniqueConstraint("run_id", "identity_id",
                         name="uq_identity_feature_cache_run_identity"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("feature_cache_run.id"), nullable=False, index=True)
    identity_id: Mapped[int] = mapped_column(
        ForeignKey("face_identity.id"), nullable=False)
    feature: Mapped[BLOB] = mapped_column(BLOB, nullable=False)
    input_revision: Mapped[str | None] = mapped_column(Text)
    crop_id: Mapped[int | None] = mapped_column(Integer)
    feature_hash: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class AnalysisFace(Base):
    """外部分析结果中的可评分面容；分析不进入 Video/FaceIdentity 主库。"""

    __tablename__ = "analysis_face"
    __table_args__ = (
        Index("ix_analysis_face_token_index", "token", "face_index"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token: Mapped[str] = mapped_column(Text, nullable=False)
    face_index: Mapped[int] = mapped_column(Integer, nullable=False)
    embedding: Mapped[bytes | None] = mapped_column(BLOB)
    base_score: Mapped[float | None] = mapped_column(Float)
    rep_quality: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class VideoScore(Base):
    __tablename__ = "video_score"

    video_id: Mapped[int] = mapped_column(ForeignKey("video.id"), primary_key=True)
    final_score: Mapped[float | None] = mapped_column(Float, index=True)
    base_final: Mapped[float | None] = mapped_column(Float)
    personalized_final: Mapped[float | None] = mapped_column(Float)
    identity_count: Mapped[int | None] = mapped_column(Integer)
    topk_detail: Mapped[str | None] = mapped_column(Text)  # JSON
    score_model_version: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text, default=utcnow, onupdate=utcnow)


class ScoreRun(Base):
    """H05：一次可校验、可回退的评分发布快照。"""

    __tablename__ = "score_run"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="building", index=True)
    model_version: Mapped[str | None] = mapped_column(Text)
    model_hash: Mapped[str | None] = mapped_column(Text)
    feature_schema: Mapped[str | None] = mapped_column(Text)
    label_schema: Mapped[str | None] = mapped_column(Text)
    input_revision: Mapped[str] = mapped_column(Text, nullable=False)
    aggregation_version: Mapped[str] = mapped_column(Text, nullable=False)
    ranking_version: Mapped[str] = mapped_column(Text, nullable=False)
    expected_identities: Mapped[int] = mapped_column(Integer, nullable=False)
    expected_videos: Mapped[int] = mapped_column(Integer, nullable=False)
    missing_reason: Mapped[str | None] = mapped_column(Text)
    result_summary: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)
    activated_at: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text, default=utcnow, onupdate=utcnow)


class IdentityScoreRun(Base):
    __tablename__ = "identity_score_run"
    __table_args__ = (
        Index("ix_identity_score_run_run_score", "run_id", "score"),
    )

    run_id: Mapped[int] = mapped_column(
        ForeignKey("score_run.id"), primary_key=True)
    identity_id: Mapped[int] = mapped_column(
        ForeignKey("face_identity.id"), primary_key=True)
    raw_score: Mapped[float | None] = mapped_column(Float)
    score: Mapped[float | None] = mapped_column(Float)
    input_revision: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class IncrementalIdentityScore(Base):
    __tablename__ = "incremental_identity_score"

    run_id: Mapped[int] = mapped_column(ForeignKey("score_run.id"), primary_key=True)
    identity_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    input_revision: Mapped[str] = mapped_column(Text, primary_key=True)
    model_hash: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    raw_score: Mapped[float | None] = mapped_column(Float)
    score: Mapped[float | None] = mapped_column(Float)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)
    updated_at: Mapped[str] = mapped_column(Text, default=utcnow, onupdate=utcnow)


class VideoScoreRun(Base):
    __tablename__ = "video_score_run"
    __table_args__ = (
        Index("ix_video_score_run_run_final", "run_id", "final_score"),
    )

    run_id: Mapped[int] = mapped_column(
        ForeignKey("score_run.id"), primary_key=True)
    video_id: Mapped[int] = mapped_column(
        ForeignKey("video.id"), primary_key=True)
    final_score: Mapped[float | None] = mapped_column(Float)
    base_final: Mapped[float | None] = mapped_column(Float)
    personalized_final: Mapped[float | None] = mapped_column(Float)
    eligible_count: Mapped[int] = mapped_column(Integer, nullable=False)
    scored_count: Mapped[int] = mapped_column(Integer, nullable=False)
    detail: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)


class Job(Base):
    __tablename__ = "job"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(Text, nullable=False)  # scan | process | train
    status: Mapped[str] = mapped_column(Text, nullable=False, default="queued", index=True)
    done: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    params: Mapped[str | None] = mapped_column(Text)   # JSON
    result: Mapped[str | None] = mapped_column(Text)   # JSON（scan 报告 / train 指标等）
    detail: Mapped[str | None] = mapped_column(Text)   # R14：细粒度进度文本（帧级/分相）
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, default=utcnow)
    started_at: Mapped[str | None] = mapped_column(Text)
    finished_at: Mapped[str | None] = mapped_column(Text)


class KVSetting(Base):
    __tablename__ = "kv_setting"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False, default="{}")  # JSON
    updated_at: Mapped[str] = mapped_column(Text, default=utcnow, onupdate=utcnow)
