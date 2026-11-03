"""S4 independent blind A/B annotation batches.

Annotation results are deliberately not copied into user_rating,
pair_comparison, feedback_event, or personalizer training inputs.
"""
from __future__ import annotations

import hashlib
import json
import random
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (BlindAnnotationPair, BlindAnnotationSession, Face,
                           FaceIdentity, FaceScore, FeedbackSubject,
                           StimulusRevision, UserRating, Video)
from app.db.models import utcnow
from app.services import streamer

RANDOM_SAMPLING_VERSION = "blind-random-v1"
STRATIFIED_SAMPLING_VERSION = "blind-stratified-v1"
VALID_ANSWERS = {"prefer_left", "prefer_right", "tie", "unclear", "skip"}
VALID_STRATEGIES = {"random", "stratified"}


def _score_bucket(value: float | None) -> str:
    if value is None:
        return "missing"
    if value < 45.0:
        return "low"
    if value < 65.0:
        return "mid"
    if value < 85.0:
        return "high"
    return "top"


def _quality_bucket(value: float | None) -> str:
    if value is None:
        return "missing"
    if value < 0.35:
        return "low"
    if value < 0.60:
        return "mid"
    return "high"


def _stratified_identity_pool(
        db: Session, pool_size: int) -> tuple[list[int], dict[int, str]]:
    rated_exists = select(UserRating.id).where(
        UserRating.identity_id == FaceIdentity.id).exists()
    rows = db.execute(
        select(FaceIdentity.id, FaceScore.base_score, Face.quality_score,
               Video.dir_path, rated_exists)
        .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id)
        .outerjoin(Face, Face.id == FaceIdentity.rep_face_id)
        .outerjoin(Video, Video.id == FaceIdentity.video_id)
        .order_by(func.random())
        .limit(max(pool_size * 4, pool_size))
    ).all()
    grouped: dict[str, list[int]] = {}
    labels: dict[int, str] = {}
    for identity_id, base_score, quality, dir_path, rated in rows:
        source_hash = hashlib.sha256(
            (dir_path or "missing").encode("utf-8")).hexdigest()[:8]
        label = (f"base={_score_bucket(base_score)};"
                 f"quality={_quality_bucket(quality)};"
                 f"coverage={'rated' if rated else 'unrated'};"
                 f"source={source_hash}")
        grouped.setdefault(label, []).append(identity_id)
        labels[identity_id] = label

    selected: list[int] = []
    while len(selected) < pool_size:
        progressed = False
        for bucket in sorted(grouped):
            candidates = grouped[bucket]
            if not candidates:
                continue
            selected.append(candidates.pop())
            progressed = True
            if len(selected) == pool_size:
                break
        if not progressed:
            break
    return selected, {identity_id: labels[identity_id] for identity_id in selected}


def create_session(db: Session, *, requested_pairs: int, strategy: str = "random",
                   pool_size: int = 2000) -> BlindAnnotationSession:
    if requested_pairs < 1:
        raise ValueError("requested_pairs must be positive")
    # 在抽样前取得写锁，防止重建检查后又加入指向旧 identity 的盲测对。
    db.execute(update(BlindAnnotationSession).where(BlindAnnotationSession.id == -1)
               .values(status=BlindAnnotationSession.status))
    if strategy == "random":
        sampling_version = RANDOM_SAMPLING_VERSION
        identity_rows = db.execute(
            select(FaceIdentity.id).order_by(func.random()).limit(pool_size)
        ).scalars().all()
    elif strategy == "stratified":
        sampling_version = STRATIFIED_SAMPLING_VERSION
        identity_rows, strata = _stratified_identity_pool(db, pool_size)
    else:
        raise ValueError("strategy must be random|stratified")
    if len(identity_rows) < 2:
        raise ValueError("at least two face identities are required")

    rng = random.SystemRandom()
    candidate_ids = list(identity_rows)
    rng.shuffle(candidate_ids)
    seen_pairs: set[tuple[int, int]] = set()
    selected_pairs: list[tuple[int, int]] = []
    max_pairs = len(candidate_ids) * (len(candidate_ids) - 1) // 2
    target_pairs = min(requested_pairs, max_pairs)
    attempts = 0
    while len(selected_pairs) < target_pairs and attempts < target_pairs * 100:
        attempts += 1
        left_id, right_id = rng.sample(candidate_ids, 2)
        key = (min(left_id, right_id), max(left_id, right_id))
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        selected_pairs.append((left_id, right_id))

    if len(selected_pairs) < requested_pairs:
        raise ValueError("random identity pool cannot produce requested unique pairs")

    identity_versions = dict(db.execute(
        select(FaceIdentity.id, FaceIdentity.updated_at)
        .where(FaceIdentity.id.in_(candidate_ids))).all())
    subjects = db.execute(
        select(FeedbackSubject.legacy_identity_id, FeedbackSubject.id)
        .where(FeedbackSubject.legacy_identity_id.in_(candidate_ids))).all()
    subject_ids_by_identity = dict(subjects)
    stimulus_ids: dict[int, int] = {}
    if subject_ids_by_identity:
        stimulus_rows = db.execute(
            select(StimulusRevision.subject_id, StimulusRevision.id)
            .where(StimulusRevision.subject_id.in_(subject_ids_by_identity.values()))
            .order_by(StimulusRevision.id.desc())).all()
        latest_by_subject: dict[int, int] = {}
        for subject_id, stimulus_id in stimulus_rows:
            latest_by_subject.setdefault(subject_id, stimulus_id)
        stimulus_ids = {
            identity_id: latest_by_subject[subject_id]
            for identity_id, subject_id in subject_ids_by_identity.items()
            if subject_id in latest_by_subject
        }

    session = BlindAnnotationSession(
        strategy=strategy,
        requested_pairs=requested_pairs,
        status="active",
        manifest=json.dumps({
            "sampling_version": sampling_version,
            "score_exposure": False,
            "identity_pool_size": len(candidate_ids),
            **({"strata": strata} if strategy == "stratified" else {}),
            "pairs": [
                {"left_identity_id": left_id, "right_identity_id": right_id}
                for left_id, right_id in selected_pairs
            ],
        }, ensure_ascii=False, separators=(",", ":")),
    )
    db.add(session)
    db.flush()
    for left_id, right_id in selected_pairs:
        db.add(BlindAnnotationPair(
            session_id=session.id,
            left_identity_id=left_id,
            right_identity_id=right_id,
            low_identity_id=min(left_id, right_id),
            high_identity_id=max(left_id, right_id),
            left_stimulus_id=stimulus_ids.get(left_id),
            right_stimulus_id=stimulus_ids.get(right_id),
            left_asset_version=identity_versions.get(left_id),
            right_asset_version=identity_versions.get(right_id),
        ))
    db.flush()
    from app.services import preference_partitions
    preference_partitions.reserve_regression(db, [
        identity_id for selected in selected_pairs for identity_id in selected])
    db.commit()
    return session


def next_pair(db: Session, session_id: int) -> BlindAnnotationPair | None:
    return db.execute(
        select(BlindAnnotationPair)
        .where(BlindAnnotationPair.session_id == session_id,
               BlindAnnotationPair.status == "pending")
        .order_by(BlindAnnotationPair.id)
        .limit(1)).scalars().first()


def answer_pair(db: Session, pair_id: int, answer: str) -> BlindAnnotationPair:
    pair = db.get(BlindAnnotationPair, pair_id)
    if pair is None:
        raise LookupError(f"blind annotation pair {pair_id} not found")
    if pair.status != "pending":
        raise RuntimeError("blind annotation pair already resolved")
    if answer not in VALID_ANSWERS:
        raise ValueError("invalid blind annotation answer")
    pair.answer = answer
    pair.status = "skipped" if answer == "skip" else "answered"
    pair.answered_at = utcnow()
    db.flush()
    pending_count = db.execute(
        select(func.count()).select_from(BlindAnnotationPair)
        .where(BlindAnnotationPair.session_id == pair.session_id,
               BlindAnnotationPair.status == "pending")).scalar_one()
    session = db.get(BlindAnnotationSession, pair.session_id)
    if session is not None and pending_count == 0:
        session.status = "completed"
    db.commit()
    return pair


def _counts(db: Session, session_id: int) -> dict[str, int]:
    rows = db.execute(
        select(BlindAnnotationPair.answer, func.count())
        .where(BlindAnnotationPair.session_id == session_id)
        .group_by(BlindAnnotationPair.answer)).all()
    answers = {answer: count for answer, count in rows if answer is not None}
    total = db.execute(
        select(func.count()).select_from(BlindAnnotationPair)
        .where(BlindAnnotationPair.session_id == session_id)).scalar_one()
    pending = db.execute(
        select(func.count()).select_from(BlindAnnotationPair)
        .where(BlindAnnotationPair.session_id == session_id,
               BlindAnnotationPair.status == "pending")).scalar_one()
    return {
        "total": total,
        "pending": pending,
        "answered": sum(count for key, count in answers.items() if key != "skip"),
        "skipped": answers.get("skip", 0),
        "prefer_left": answers.get("prefer_left", 0),
        "prefer_right": answers.get("prefer_right", 0),
        "tie": answers.get("tie", 0),
        "unclear": answers.get("unclear", 0),
    }


def session_detail(db: Session, session: BlindAnnotationSession) -> dict:
    return {
        "id": session.id,
        "strategy": session.strategy,
        "requested_pairs": session.requested_pairs,
        "status": session.status,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
        "progress": _counts(db, session.id),
    }


def _blind_item(db: Session, identity_id: int, asset_version: str | None) -> dict:
    identity = db.get(FaceIdentity, identity_id)
    if identity is None:
        raise LookupError(f"face identity {identity_id} not found")
    video = db.get(Video, identity.video_id)
    rep_face = db.get(Face, identity.rep_face_id) if identity.rep_face_id else None
    version = asset_version or identity.updated_at or "0"
    stream_url = metadata_url = hls_url = stream_mode = None
    if video is not None:
        stream_url = f"/api/videos/{video.id}/stream"
        metadata_url = f"/api/videos/{video.id}/metadata"
        hls_url = f"/api/videos/{video.id}/hls"
        stream_mode = streamer.decide_mode(
            video.path, video.vcodec, video.acodec, settings.transcode_enabled)
    return {
        "id": identity.id,
        "video_id": identity.video_id,
        "video_filename": video.filename if video else None,
        "stream_url": stream_url,
        "metadata_url": metadata_url,
        "hls_url": hls_url,
        "stream_mode": stream_mode,
        "duration_sec": video.duration_sec if video else None,
        "rep_thumb": f"/api/thumbs/{identity.id}.jpg?v={version}",
        "timestamp_sec": rep_face.timestamp_sec if rep_face else None,
        "n_samples": identity.n_samples,
    }


def pair_detail(db: Session, pair: BlindAnnotationPair) -> dict:
    return {
        "id": pair.id,
        "session_id": pair.session_id,
        "status": pair.status,
        "left": _blind_item(db, pair.left_identity_id, pair.left_asset_version),
        "right": _blind_item(db, pair.right_identity_id, pair.right_asset_version),
    }
