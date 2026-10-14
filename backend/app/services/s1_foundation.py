"""S1 数据底座：source/stimulus/feedback 的可恢复映射。"""
from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.db.migrations import ensure_s1_foundation
from app.db.models import FeedbackEvent, FeedbackSubject, StimulusRevision

log = logging.getLogger(__name__)


def initialize(engine: Engine, data_dir: str | Path) -> dict:
    report = ensure_s1_foundation(engine, base_path=Path(data_dir))
    if any(report.values()):
        log.info("s1 foundation backfill: %s", report)
    return report


def verify(session: Session) -> dict:
    subject_ids = {row[0] for row in session.query(FeedbackSubject.id).all()}
    invalid_subject = sum(
        1 for event in session.query(
            FeedbackEvent.subject_id, FeedbackEvent.other_subject_id)
        if any(value is not None and value not in subject_ids
               for value in (event.subject_id, event.other_subject_id)))
    return {
        "db": session.execute(text("PRAGMA quick_check")).scalar(),
        "subjects": len(subject_ids),
        "invalid_subject_references": invalid_subject,
        "legacy_events": session.query(FeedbackEvent).filter(
            (FeedbackEvent.legacy_rating_id.isnot(None)) |
            (FeedbackEvent.legacy_pair_id.isnot(None))).count(),
        "unavailable_stimuli": session.query(StimulusRevision).filter_by(
            available=0).count(),
    }
