"""重建入口与 worker 共用的人工反馈/盲测对象保护。"""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (BlindAnnotationPair, FaceIdentity, FeedbackEvent,
                           FeedbackSubject, PairComparison, PreferenceExposure, UserRating)


def protected_video_ids(session: Session, video_ids: list[int]) -> set[int]:
    referenced = select(UserRating.identity_id).union(
        select(PairComparison.winner_identity_id),
        select(PairComparison.loser_identity_id),
        select(BlindAnnotationPair.left_identity_id),
        select(BlindAnnotationPair.right_identity_id),
        select(PreferenceExposure.left_identity_id),
        select(PreferenceExposure.right_identity_id),
        select(FeedbackSubject.legacy_identity_id).where(
            FeedbackSubject.id.in_(select(FeedbackEvent.subject_id).union(
                select(FeedbackEvent.other_subject_id)))),
    )
    return set(session.execute(select(FaceIdentity.video_id).where(
        FaceIdentity.video_id.in_(video_ids),
        FaceIdentity.id.in_(referenced))).scalars())
