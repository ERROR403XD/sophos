"""先固定用途和刺激物，再原子保存一次日常偏好反馈。"""
from __future__ import annotations

import hashlib
import json
import random
import uuid
from pathlib import Path

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (FaceIdentity, FeedbackEvent, PairComparison, PreferenceExposure,
                           StimulusRevision, UserRating, utcnow)
from app.services import blind_annotations, feedback_events, preference_partitions as partitions

SINGLE_ANSWERS = {"like", "dislike", "skip", "unclear", "score"}
PAIR_ANSWERS = {"prefer_left", "prefer_right", "both_like", "both_dislike", "tie", "unclear", "skip"}


def _stimulus(session: Session, identity_id: int) -> StimulusRevision:
    subject = feedback_events.ensure_identity_subject(session, identity_id)
    stimulus = feedback_events.ensure_identity_stimulus(session, subject)
    if not stimulus.available:
        raise LookupError("representative thumbnail is unavailable")
    return stimulus


def _choose(session: Session, mode: str, source: str, generation: dict) -> list[int]:
    exposed = select(PreferenceExposure.left_identity_id).union(
        select(PreferenceExposure.right_identity_id).where(
            PreferenceExposure.right_identity_id.is_not(None)))
    candidates = list(session.scalars(select(FaceIdentity.id).where(
        FaceIdentity.id.not_in(exposed)).order_by(func.random()).limit(128)))
    available = []
    for identity_id in candidates:
        group = partitions.assign(session, identity_id, generation=generation)
        if group.quarantined:
            continue
        try:
            _stimulus(session, identity_id)
        except LookupError:
            continue
        available.append((identity_id, group.id))
        if mode == "single":
            return [identity_id]
        if source == "random":
            compatible = [(candidate_id, partitions.root_group(session, group_id))
                          for candidate_id, group_id in available[:-1]]
            current = partitions.root_group(session, group.id)
            for candidate_id, candidate_group in compatible:
                if (not current.quarantined and not candidate_group.quarantined
                        and current.role == candidate_group.role):
                    return [candidate_id, identity_id]
        elif len(available) >= 16:
            break
    available = [(identity_id, partitions.root_group(session, group_id))
                 for identity_id, group_id in available]
    available = [(identity_id, group) for identity_id, group in available if not group.quarantined]
    for left_id, left_group in available:
        compatible = [(identity_id, group) for identity_id, group in available
                      if identity_id != left_id and group.role == left_group.role]
        if not compatible:
            continue
        if source == "diverse":
            left = partitions._decode(session.get(FaceIdentity, left_id).mean_embedding)

            def diversity(candidate):
                identity_id, group = candidate
                right = partitions._decode(session.get(FaceIdentity, identity_id).mean_embedding)
                similarity = float(np.dot(left, right)) if left is not None and right is not None else 1.0
                return group.id == left_group.id, similarity

            compatible.sort(key=diversity)
        return [left_id, compatible[0][0]]
    raise LookupError("no eligible unseen feedback item in the sampled pool")


def create(session: Session, *, mode: str = "single", source: str = "random",
           identity_ids: list[int] | None = None) -> PreferenceExposure:
    if mode not in ("single", "pair") or source not in ("random", "diverse", "browse"):
        raise ValueError("invalid feedback mode or source")
    if source == "diverse" and mode != "pair":
        raise ValueError("diverse sampling requires pair mode")
    if (source == "browse") != (identity_ids is not None):
        raise ValueError("explicit identities require browse source")
    generation = partitions.initialize(session, settings.final_models_dir())
    selected = list(identity_ids) if identity_ids is not None else _choose(session, mode, source, generation)
    if (len(selected) != (1 if mode == "single" else 2) or len(set(selected)) != len(selected)
            or any(type(identity_id) is not int or identity_id < 1 for identity_id in selected)):
        raise ValueError("invalid identities for feedback mode")
    groups = [partitions.assign(session, identity_id, generation=generation) for identity_id in selected]
    if source == "browse":
        for identity_id in selected:
            partitions.record_unblinded(session, identity_id)
    groups = [partitions.root_group(session, group.id) for group in groups]
    if len({group.role for group in groups}) != 1:
        raise ValueError("comparison identities belong to different data partitions")
    if len(selected) == 2 and random.SystemRandom().getrandbits(1):
        selected.reverse()
        groups.reverse()
    stimuli = [_stimulus(session, identity_id) for identity_id in selected]
    exposure = PreferenceExposure(
        id=str(uuid.uuid4()), left_identity_id=selected[0],
        right_identity_id=selected[1] if mode == "pair" else None,
        left_group_id=groups[0].id, right_group_id=groups[1].id if mode == "pair" else None,
        left_stimulus_id=stimuli[0].id, right_stimulus_id=stimuli[1].id if mode == "pair" else None,
        role=groups[0].role, source=source, score_exposure=int(source == "browse"))
    session.add(exposure)
    session.flush()
    return exposure


def get(session: Session, exposure_id: str) -> PreferenceExposure:
    exposure = session.get(PreferenceExposure, exposure_id, populate_existing=True)
    if exposure is None:
        raise LookupError("preference exposure not found")
    return exposure


def detail(session: Session, exposure: PreferenceExposure) -> dict:
    items = {}
    for side in ("left", "right"):
        identity_id = getattr(exposure, f"{side}_identity_id")
        if identity_id is not None:
            item = blind_annotations._blind_item(session, identity_id, None)
            item["rep_thumb"] = f"/api/preference/exposures/{exposure.id}/asset/{side}"
            items[side] = item
    return {"id": exposure.id, "mode": "pair" if exposure.right_identity_id else "single",
            "source": exposure.source, "score_exposure": bool(exposure.score_exposure),
            "status": "undone" if exposure.undone_at else "answered" if exposure.answer else "pending",
            **items}


def asset(session: Session, exposure: PreferenceExposure, side: str) -> bytes:
    if side not in ("left", "right") or getattr(exposure, f"{side}_identity_id") is None:
        raise LookupError("exposure side not found")
    stimulus = session.get(StimulusRevision, getattr(exposure, f"{side}_stimulus_id"))
    if stimulus is None or not stimulus.available or not stimulus.asset_location:
        raise LookupError("exposure stimulus unavailable")
    root = (Path(settings.data_dir) / "thumbs").resolve()
    path = (root / stimulus.asset_location).resolve()
    if not path.is_relative_to(root):
        raise LookupError("invalid exposure asset location")
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise LookupError("exposure stimulus unavailable") from exc
    if hashlib.sha256(content).hexdigest() != stimulus.content_hash:
        raise RuntimeError("displayed stimulus changed; request a new exposure")
    return content


def answer(session: Session, exposure_id: str, choice: str, score: int | None = None) -> dict:
    partitions._lock(session)
    exposure = get(session, exposure_id)
    allowed = PAIR_ANSWERS if exposure.right_identity_id else SINGLE_ANSWERS
    if choice not in allowed or (choice == "score" and (type(score) is not int or not 1 <= score <= 10)):
        raise ValueError("invalid feedback answer")
    if choice != "score" and score is not None:
        raise ValueError("numeric score is only valid for the score answer")
    if exposure.answer is not None:
        response = json.loads(exposure.response_json)
        if (response["answer"], response.get("score")) != (choice, score):
            raise RuntimeError("exposure already answered differently")
        return {**response, "undone": bool(exposure.undone_at)}
    for side in ("left", "right"):
        identity_id = getattr(exposure, f"{side}_identity_id")
        if identity_id is not None:
            if choice not in ("skip", "unclear"):
                asset(session, exposure, side)
            partitions.assign(session, identity_id)
    events = []
    if choice in ("prefer_left", "prefer_right"):
        winner_left = choice == "prefer_left"
        pair = PairComparison(
            winner_identity_id=exposure.left_identity_id if winner_left else exposure.right_identity_id,
            loser_identity_id=exposure.right_identity_id if winner_left else exposure.left_identity_id)
        session.add(pair)
        session.flush()
        events.append(feedback_events.record_pair(session, pair, exposure=exposure))
    elif choice in ("like", "dislike", "both_like", "both_dislike", "score"):
        identifiers = [exposure.left_identity_id]
        if choice.startswith("both_"):
            identifiers.append(exposure.right_identity_id)
        for identity_id in identifiers:
            rating = UserRating(identity_id=identity_id,
                rating_type="score" if choice == "score" else "thumbs",
                rating_value=str(score) if choice == "score" else "up" if choice in ("like", "both_like") else "down")
            session.add(rating)
            session.flush()
            events.append(feedback_events.record_rating(session, rating, exposure=exposure))
    else:
        left = session.get(StimulusRevision, exposure.left_stimulus_id)
        right = session.get(StimulusRevision, exposure.right_stimulus_id) if exposure.right_stimulus_id else None
        event = FeedbackEvent(event_type=choice, event_value=choice, subject_id=left.subject_id,
            stimulus_id=left.id, other_subject_id=right.subject_id if right else None,
            other_stimulus_id=right.id if right else None, exposure_id=exposure.id,
            source=f"preference:{exposure.source}", created_at=utcnow())
        session.add(event)
        session.flush()
        events.append(event)
    response = {"ok": True, "exposure_id": exposure.id, "answer": choice, "score": score,
                "event_ids": [event.id for event in events], "undone": False}
    exposure.answer = choice
    exposure.answered_at = utcnow()
    exposure.response_json = json.dumps(response, sort_keys=True)
    session.flush()
    return response


def undo(session: Session, exposure_id: str) -> dict:
    partitions._lock(session)
    exposure = get(session, exposure_id)
    if exposure.answer is None:
        raise RuntimeError("exposure has not been answered")
    if not exposure.undone_at:
        events = list(session.scalars(select(FeedbackEvent).where(
            FeedbackEvent.exposure_id == exposure.id, FeedbackEvent.replaces_event_id.is_(None))))
        for event in events:
            if event.legacy_rating_id is not None:
                rating = session.get(UserRating, event.legacy_rating_id)
                if rating is not None:
                    session.delete(rating)
            if event.legacy_pair_id is not None:
                pair = session.get(PairComparison, event.legacy_pair_id)
                if pair is not None:
                    session.delete(pair)
            feedback_events.record_undo(session, event)
        exposure.undone_at = utcnow()
        session.flush()
    return {"ok": True, "kind": "exposure", "exposure_id": exposure.id, "undone": True}


def preview(session: Session, exposure: PreferenceExposure, side: str, page: int) -> dict:
    if side not in ("left", "right"):
        raise LookupError("exposure side not found")
    identity_id = getattr(exposure, f"{side}_identity_id")
    identity = session.get(FaceIdentity, identity_id) if identity_id else None
    if identity is None:
        raise LookupError("exposure identity not found")
    identifiers = list(session.scalars(select(FaceIdentity.id).where(
        FaceIdentity.video_id == identity.video_id).order_by(FaceIdentity.id)
        .offset((max(1, page) - 1) * 50).limit(51)))
    for identifier in identifiers[:50]:
        partitions.assign(session, identifier)
    return {"items": [blind_annotations._blind_item(session, identifier, None) for identifier in identifiers[:50]],
            "has_more": len(identifiers) > 50}
