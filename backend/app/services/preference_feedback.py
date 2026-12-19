"""先固定用途和刺激物，再原子保存一次日常偏好反馈。"""
from __future__ import annotations

import hashlib
import heapq
import json
import random
import uuid
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (FaceIdentity, FaceScore, FeedbackEvent, PairComparison, PreferenceExposure,
                           PreferenceGroup, PreferenceVideoGroup, StimulusRevision, UserRating,
                           Video, utcnow)
from app.services import (blind_annotations, feedback_events, preference_partitions as partitions,
                          scoring_inputs, thumbs)

SINGLE_ANSWERS = {"like", "dislike", "skip", "unclear", "score"}
PAIR_ANSWERS = {"prefer_left", "prefer_right", "both_like", "both_dislike", "tie", "unclear", "skip"}


def _stimulus(session: Session, identity_id: int) -> StimulusRevision:
    subject = feedback_events.ensure_identity_subject(session, identity_id)
    stimulus = feedback_events.ensure_identity_stimulus(session, subject)
    if not stimulus.available:
        raise LookupError("representative thumbnail is unavailable")
    return stimulus


def _activity(session: Session):
    """按当前根组合并已展示次数。撤销、跳过和待答都已实际展示过。"""
    aliases = partitions.group_aliases(session)
    counts = Counter()
    for column in (PreferenceExposure.left_group_id, PreferenceExposure.right_group_id):
        for group_id, count in session.execute(select(column, func.count())
                                               .where(column.is_not(None)).group_by(column)):
            counts[aliases.get(group_id, group_id)] += count
    consumed = partitions.consumed_roots(session, aliases)
    return counts, consumed


def _candidate_videos(session: Session, generation: dict, unseen, counts, consumed):
    """同一已知组只抽一张票。未分组视频以预分配用途排队，最终用途以近邻检查为准。"""
    rows = session.execute(
        select(Video.id, Video.created_at, PreferenceVideoGroup.group_id,
               PreferenceGroup.role, PreferenceGroup.quarantined)
        .outerjoin(PreferenceVideoGroup, PreferenceVideoGroup.video_id == Video.id)
        .outerjoin(PreferenceGroup, PreferenceGroup.id == PreferenceVideoGroup.group_id)
        .where(Video.status == "done", select(FaceIdentity.id).where(
            FaceIdentity.video_id == Video.id, unseen).exists()))
    buckets = {True: defaultdict(list), False: defaultdict(list)}
    for video_id, created_at, group_id, role, quarantined in rows:
        if quarantined or role == "regression" or group_id in consumed:
            continue
        prospective = partitions.is_prospective(video_id, created_at, generation)
        fresh = (role == "fresh_test" if role else
                 prospective and partitions._role(generation["seed"], video_id, True) == "fresh_test")
        if fresh and (not prospective or counts[group_id]):
            continue
        buckets[fresh][group_id or -video_id].append(video_id)
    return buckets


def _sample_group(session: Session, videos, unseen, generation):
    for video_id in videos:
        identities = session.scalars(select(FaceIdentity.id).where(
            FaceIdentity.video_id == video_id, unseen).order_by(func.random()))
        for identifier in identities:
            if not thumbs.thumb_path(identifier).is_file():
                continue
            group = partitions.assign(session, identifier, generation=generation)
            if group.quarantined or group.role == "regression":
                return None
            if group.role == "fresh_test":
                base = session.scalar(select(FaceScore.base_score).where(
                    FaceScore.identity_id == identifier))
                embedding = session.get(FaceIdentity, identifier).mean_embedding
                if not scoring_inputs.valid_score(base) or partitions._decode(embedding) is None:
                    continue
            return identifier, group
    return None


def _candidates(session: Session, bucket, unseen, generation, counts):
    rng = random.SystemRandom()
    keys = list(bucket)
    rng.shuffle(keys)
    queue = [(counts[key], order, key) for order, key in enumerate(keys)]
    heapq.heapify(queue)
    while queue:
        priority, order, key = heapq.heappop(queue)
        videos = bucket[key]
        rng.shuffle(videos)
        candidate = _sample_group(session, videos, unseen, generation)
        if candidate is None:
            continue
        # 未绑定视频可能归入已经曝光过的组。按真实次数排回原随机顺序。
        actual = counts[candidate[1].id]
        if actual > priority:
            heapq.heappush(queue, (actual, order, key))
            continue
        yield candidate


def _pick_pair(session: Session, available, source, fresh):
    counts, consumed = _activity(session)
    by_role = defaultdict(dict)
    for group_id, identifier in available.items():
        group = partitions.root_group(session, group_id)
        if group.quarantined or group.id in consumed or (group.role == "fresh_test") != fresh:
            continue
        if fresh and (counts[group.id] or group.origin != "prospective"):
            continue
        by_role[group.role].setdefault(group.id, identifier)
    for candidates in by_role.values():
        if len(candidates) < 2:
            continue
        left, *others = candidates.values()
        if source == "random":
            return [left, others[0]]
        vector = partitions._decode(session.get(FaceIdentity, left).mean_embedding)

        def similarity(identifier):
            other = partitions._decode(session.get(FaceIdentity, identifier).mean_embedding)
            return float(vector @ other) if vector is not None and other is not None else 1.0

        return [left, min(others, key=similarity)]
    return None


def _choose(session: Session, mode: str, source: str, generation: dict) -> list[int]:
    exposed = select(PreferenceExposure.left_identity_id).union(
        select(PreferenceExposure.right_identity_id).where(
            PreferenceExposure.right_identity_id.is_not(None)))
    unseen = FaceIdentity.id.not_in(exposed)
    counts, consumed = _activity(session)
    buckets = _candidate_videos(session, generation, unseen, counts, consumed)
    fresh_first = False
    if mode == "pair" and source == "random":
        previous = session.scalar(select(func.count()).select_from(PreferenceExposure).where(
            PreferenceExposure.source == "random", PreferenceExposure.right_identity_id.is_not(None)))
        fresh_first = previous % settings.preference_fresh_pair_interval == 0

    # 预分配只影响查找顺序。新发现的近邻可能改变用途、合并组或触发隔离。
    pools = {True: {}, False: {}}
    for fresh in (fresh_first, not fresh_first):
        candidates = _candidates(session, buckets[fresh], unseen, generation, counts)
        for identifier, group in candidates:
            actual = group.role == "fresh_test"
            if group.id in consumed or (actual and counts[group.id]):
                continue
            if mode == "single":
                return [identifier]
            if group.id in pools[actual]:
                continue
            pools[actual][group.id] = identifier
            if actual != fresh or len(pools[fresh]) < (2 if source == "random" else 16):
                continue
            pair = _pick_pair(session, pools[fresh], source, fresh)
            if pair:
                return pair
        # 多样性池允许不足 16 组。近邻重新归组后也要检查另一用途的候选。
        for available in (fresh, not fresh):
            if len(pools[available]) >= 2:
                pair = _pick_pair(session, pools[available], source, available)
                if pair:
                    return pair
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
