"""S1：反馈事件与刺激物版本的同事务写入。"""
from __future__ import annotations

import hashlib
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (AnalysisFace, FaceIdentity, FeedbackEvent,
                           FeedbackSubject, MediaSource, PairComparison,
                           PreferenceExposure, StimulusRevision, UserRating, Video, utcnow)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def ensure_identity_subject(session: Session, identity_id: int) -> FeedbackSubject:
    subject = session.execute(select(FeedbackSubject).where(
        FeedbackSubject.legacy_identity_id == identity_id)).scalar_one_or_none()
    if subject is not None:
        return subject
    identity = session.get(FaceIdentity, identity_id)
    if identity is None:
        raise ValueError(f"identity {identity_id} not found")
    video = session.get(Video, identity.video_id)
    source = None
    if video is not None:
        source = session.execute(select(MediaSource).where(
            MediaSource.legacy_video_id == video.id)).scalar_one_or_none()
    if source is None:
        source = MediaSource(
            source_type="video",
            legacy_video_id=video.id if video is not None else None,
            location=video.path if video is not None else "unavailable")
        if video is None:
            source.available = 0
        session.add(source)
        session.flush()
    subject = FeedbackSubject(subject_type="video_identity",
                              media_source_id=source.id,
                              legacy_identity_id=identity.id)
    session.add(subject)
    session.flush()
    return subject


def ensure_analysis_subject(session: Session, face: AnalysisFace) -> FeedbackSubject:
    subject = session.execute(select(FeedbackSubject).where(
        FeedbackSubject.legacy_analysis_face_id == face.id)).scalar_one_or_none()
    if subject is not None:
        return subject
    subject = FeedbackSubject(
        subject_type="analysis_face",
        legacy_analysis_face_id=face.id)
    session.add(subject)
    session.flush()
    return subject


def ensure_identity_stimulus(session: Session,
                             subject: FeedbackSubject) -> StimulusRevision:
    identity = session.get(FaceIdentity, subject.legacy_identity_id)
    if identity is None:
        raise ValueError("identity subject is missing its legacy identity")
    rel = f"{identity.id // 1000:03d}/{identity.id}.jpg"
    path = Path(settings.data_dir) / "thumbs" / rel
    content_hash = (_file_sha256(path) if path.is_file()
                    else "stimulus_unavailable")
    return _ensure_stimulus(session, subject.id, content_hash, rel,
                            "representative_thumbnail_v1")


def ensure_analysis_stimulus(session: Session, subject: FeedbackSubject,
                             face: AnalysisFace) -> StimulusRevision:
    rel = f"analyze/{face.token}/face_{face.face_index}.jpg"
    path = Path(settings.data_dir) / rel
    content_hash = (_file_sha256(path) if path.is_file()
                    else "stimulus_unavailable")
    return _ensure_stimulus(session, subject.id, content_hash, rel,
                            "analysis_thumbnail_v1")


def _ensure_stimulus(session: Session, subject_id: int, content_hash: str,
                     asset_location: str, generation_rule: str) -> StimulusRevision:
    stimulus = session.execute(select(StimulusRevision).where(
        StimulusRevision.subject_id == subject_id,
        StimulusRevision.content_hash == content_hash)).scalar_one_or_none()
    if stimulus is not None:
        return stimulus
    stimulus = StimulusRevision(
        subject_id=subject_id, content_hash=content_hash,
        asset_location=asset_location, generation_rule=generation_rule,
        available=0 if content_hash == "stimulus_unavailable" else 1)
    session.add(stimulus)
    session.flush()
    return stimulus


def _reserve_historical_id(session: Session, record, legacy_column) -> None:
    table_column = (PairComparison.id if legacy_column is FeedbackEvent.legacy_pair_id
                    else UserRating.id)
    if session.execute(select(FeedbackEvent.id).where(
            legacy_column == record.id)).scalar_one_or_none() is None:
        return
    event_max = session.execute(select(
        legacy_column).where(legacy_column.is_not(None)).order_by(
        legacy_column.desc())).scalars().first() or record.id
    table_max = session.execute(select(table_column).order_by(
        table_column.desc())).scalars().first() or record.id
    record.id = max(record.id, event_max, table_max) + 1
    session.flush()


def record_rating(session: Session, rating: UserRating,
                  *, analysis_face: AnalysisFace | None = None,
                  exposure: PreferenceExposure | None = None) -> FeedbackEvent:
    if exposure is None:
        from app.services import preference_partitions
        preference_partitions.record_unblinded(session, rating.identity_id)
    _reserve_historical_id(session, rating, FeedbackEvent.legacy_rating_id)
    if rating.identity_id >= 0:
        subject = ensure_identity_subject(session, rating.identity_id)
        stimulus = ensure_identity_stimulus(session, subject)
    else:
        if analysis_face is None or analysis_face.id != -rating.identity_id:
            raise ValueError("analysis rating is missing its AnalysisFace")
        subject = ensure_analysis_subject(session, analysis_face)
        stimulus = ensure_analysis_stimulus(session, subject, analysis_face)
    event = FeedbackEvent(
        event_type=rating.rating_type, event_value=rating.rating_value,
        subject_id=subject.id, stimulus_id=stimulus.id,
        legacy_rating_id=rating.id, source="current",
        created_at=rating.created_at or utcnow())
    if exposure is not None:
        event.exposure_id = exposure.id
        event.source = f"preference:{exposure.source}"
        event.stimulus_id = (exposure.left_stimulus_id
                            if rating.identity_id == exposure.left_identity_id
                            else exposure.right_stimulus_id)
    session.add(event)
    session.flush()
    return event


def record_pair(session: Session, pair, *, exposure: PreferenceExposure | None = None) -> FeedbackEvent:
    if exposure is None:
        from app.services import preference_partitions
        preference_partitions.record_unblinded(session, pair.winner_identity_id)
        preference_partitions.record_unblinded(session, pair.loser_identity_id)
    _reserve_historical_id(session, pair, FeedbackEvent.legacy_pair_id)
    winner_subject = ensure_identity_subject(session, pair.winner_identity_id)
    loser_subject = ensure_identity_subject(session, pair.loser_identity_id)
    winner_stimulus = ensure_identity_stimulus(session, winner_subject)
    loser_stimulus = ensure_identity_stimulus(session, loser_subject)
    event = FeedbackEvent(
        event_type="pair", event_value="prefer",
        subject_id=winner_subject.id, stimulus_id=winner_stimulus.id,
        other_subject_id=loser_subject.id,
        other_stimulus_id=loser_stimulus.id,
        legacy_pair_id=pair.id, source="current",
        created_at=pair.created_at or utcnow())
    if exposure is not None:
        event.exposure_id = exposure.id
        event.source = f"preference:{exposure.source}"
        winner_left = pair.winner_identity_id == exposure.left_identity_id
        event.stimulus_id = exposure.left_stimulus_id if winner_left else exposure.right_stimulus_id
        event.other_stimulus_id = exposure.right_stimulus_id if winner_left else exposure.left_stimulus_id
    session.add(event)
    session.flush()
    return event


def record_undo(session: Session, target: FeedbackEvent) -> FeedbackEvent:
    event = FeedbackEvent(
        event_type=f"undo:{target.event_type}", event_value=target.event_value,
        subject_id=target.subject_id, stimulus_id=target.stimulus_id,
        other_subject_id=target.other_subject_id,
        other_stimulus_id=target.other_stimulus_id,
        exposure_id=target.exposure_id,
        replaces_event_id=target.id, source="current", created_at=utcnow())
    session.add(event)
    session.flush()
    return event


def latest_undoable_event(session: Session) -> FeedbackEvent | None:
    replaced_ids = select(FeedbackEvent.replaces_event_id).where(
        FeedbackEvent.replaces_event_id.is_not(None)).scalar_subquery()
    return session.execute(
        select(FeedbackEvent)
        .where(FeedbackEvent.event_type.in_(("score", "thumbs", "pair", "tie", "unclear", "skip")))
        .where(FeedbackEvent.id.not_in(replaced_ids))
        .order_by(FeedbackEvent.created_at.desc(), FeedbackEvent.id.desc())
    ).scalars().first()
