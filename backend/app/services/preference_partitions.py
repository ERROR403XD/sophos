"""反馈前固定数据用途；视频和疑似近重复只用于保守隔离，不作人物真值。"""
from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path

import numpy as np
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db.models import (BlindAnnotationPair, FaceIdentity, FeedbackEvent, KVSetting, PairComparison,
                           PreferenceGroup, PreferenceObservation, PreferenceTestUse, PreferenceVideoGroup,
                           UserRating, Video, utcnow)
from app.services import preference_protocol

GENERATION_KEY = "preference_partition_generation"
PROTOCOL = "preference-group-split-v1"
SIMILARITY_THRESHOLD = 0.75


def _lock(session: Session) -> None:
    session.execute(update(KVSetting).where(KVSetting.key == GENERATION_KEY)
                    .values(value=KVSetting.value, updated_at=KVSetting.updated_at))


def _decode(embedding) -> np.ndarray | None:
    if embedding is None or len(embedding) != 2048:
        return None
    vector = np.frombuffer(embedding, dtype=np.float32)
    if not np.isfinite(vector).all() or np.linalg.norm(vector) == 0:
        return None
    return vector / np.linalg.norm(vector)


def _role(seed: str, video_id: int, prospective: bool) -> str:
    bucket = int(hashlib.sha256(f"{seed}:{video_id}".encode()).hexdigest()[:8], 16) / 2 ** 32
    if prospective:
        return "fresh_test" if bucket < 0.15 else "validation" if bucket < 0.30 else "training"
    return "validation" if bucket < 0.20 else "training"


def root_group(session: Session, group_id: int) -> PreferenceGroup:
    session.flush()
    visited = set()
    while group_id not in visited:
        visited.add(group_id)
        group = session.get(PreferenceGroup, group_id, populate_existing=True)
        if group is None:
            raise ValueError("missing preference group")
        if group.parent_id is None:
            return group
        group_id = group.parent_id
    raise ValueError("cyclic preference group")


def group_aliases(session: Session) -> dict[int, int]:
    """批量追溯已合并的组。曝光和测试消费仍保留当时的组号。"""
    parents = dict(session.execute(select(PreferenceGroup.id, PreferenceGroup.parent_id)
                                   .where(PreferenceGroup.parent_id.is_not(None))).all())
    for start in parents:
        root = start
        seen = set()
        while root in parents:
            if root in seen:
                raise ValueError("cyclic preference group")
            seen.add(root)
            root = parents[root]
        parents[start] = root
    return parents


def consumed_roots(session: Session, aliases: dict[int, int]) -> dict[int, set[int]]:
    consumed = {}
    for group_id, update_id in session.execute(select(PreferenceTestUse.group_id,
                                                       PreferenceTestUse.update_id)):
        consumed.setdefault(aliases.get(group_id, group_id), set()).add(update_id)
    return consumed


def is_prospective(video_id: int, created_at: str, generation: dict) -> bool:
    return bool(video_id > generation["video_cutoff"] and created_at
                and created_at > generation["created_at"])


def _remember(session: Session, identity: FaceIdentity, group_id: int) -> None:
    embedding = identity.mean_embedding
    embedding_hash = hashlib.sha256(embedding or b"").hexdigest()
    if session.get(PreferenceObservation, (identity.id, embedding_hash)) is None:
        vector = _decode(embedding)
        session.add(PreferenceObservation(identity_id=identity.id, embedding_hash=embedding_hash,
            group_id=group_id, embedding=vector.tobytes() if vector is not None else None))
        session.flush()


def initialize(session: Session, models_dir: Path | None = None) -> dict:
    _lock(session)
    stored = session.get(KVSetting, GENERATION_KEY, populate_existing=True)
    if stored is not None:
        return json.loads(stored.value)
    generation = {"protocol": PROTOCOL, "seed": str(uuid.uuid4()), "created_at": utcnow(),
                  "video_cutoff": session.scalar(select(func.max(Video.id))) or 0,
                  "similarity_threshold": SIMILARITY_THRESHOLD,
                  "similarity_is_identity_truth": False,
                  "historical_answers_are_fresh": False,
                  "historical_protocol": preference_protocol.PROTOCOL,
                  "historical_seed": preference_protocol.SEED,
                  "baseline_training_manifest_known": False}
    reserved = set(session.scalars(select(BlindAnnotationPair.left_identity_id)))
    reserved.update(session.scalars(select(BlindAnnotationPair.right_identity_id)))
    identities = set(session.scalars(select(UserRating.identity_id))) | reserved
    for winner, loser in session.execute(select(PairComparison.winner_identity_id,
                                                PairComparison.loser_identity_id)):
        identities.update((winner, loser))
    if models_dir is not None:
        from app.services import personalizer
        active = personalizer.active_version(session)
        if active:
            try:
                model = personalizer._load(models_dir, active)
                manifest = model.get("training_manifest") or {}
                identities.update(identity_id for identity_id in manifest.get("identity_ids", [])
                                  if type(identity_id) is int)
                generation["baseline_training_manifest_known"] = bool(manifest)
            except (ValueError, OSError, KeyError):
                generation["baseline_training_manifest_known"] = False
    objects, rows = {}, {}
    identifiers = sorted(identity_id for identity_id in identities if identity_id > 0)
    for start in range(0, len(identifiers), 500):
        for identity in session.scalars(select(FaceIdentity).where(
                FaceIdentity.id.in_(identifiers[start:start + 500]))):
            vector = _decode(identity.mean_embedding)
            objects[identity.id] = {"video_id": identity.video_id,
                                   "feature": np.r_[np.frombuffer(identity.mean_embedding, dtype=np.float32), 0, 0]
                                   if vector is not None else None}
            rows[identity.id] = identity
    grouped, _ = preference_protocol.correlated_groups(objects, SIMILARITY_THRESHOLD)
    historical = preference_protocol.partition_manifest(objects, grouped, reserved, [], [])
    clusters = {}
    for identity_id, cluster in grouped.items():
        clusters.setdefault(cluster, []).append(identity_id)
    for members in clusters.values():
        video_ids = sorted({rows[identity_id].video_id for identity_id in members})
        role = historical["group_assignments"][str(members[0])]["split"]
        group = PreferenceGroup(role=role, origin="historical", quarantined=0)
        session.add(group)
        session.flush()
        for video_id in video_ids:
            session.add(PreferenceVideoGroup(video_id=video_id, group_id=group.id))
        for identity_id in members:
            _remember(session, rows[identity_id], group.id)
    session.add(KVSetting(key=GENERATION_KEY, value=json.dumps(generation, sort_keys=True)))
    session.flush()
    return generation


def _merge(session: Session, identifiers: set[int]) -> PreferenceGroup:
    roots = {root_group(session, group_id).id for group_id in identifiers}
    groups = [session.get(PreferenceGroup, group_id) for group_id in sorted(roots)]
    primary = groups[0]
    if len({group.role for group in groups}) > 1 or any(group.quarantined for group in groups):
        primary.quarantined = 1
        primary.reason = "cross_partition_similarity"
    if any(group.origin == "historical" for group in groups):
        primary.origin = "historical"
    for group in groups[1:]:
        group.parent_id = primary.id
        if primary.quarantined:
            group.quarantined = 1
            group.reason = primary.reason
        session.execute(update(PreferenceVideoGroup).where(PreferenceVideoGroup.group_id == group.id)
                        .values(group_id=primary.id))
        session.execute(update(PreferenceObservation).where(PreferenceObservation.group_id == group.id)
                        .values(group_id=primary.id))
    session.flush()
    return primary


def assign(session: Session, identity_id: int, *, generation: dict | None = None,
           models_dir: Path | None = None) -> PreferenceGroup:
    generation = generation or initialize(session, models_dir)
    _lock(session)
    identity = session.get(FaceIdentity, identity_id, populate_existing=True)
    if identity is None:
        raise LookupError("face identity not found")
    video = session.get(Video, identity.video_id)
    prospective = bool(video and is_prospective(video.id, video.created_at, generation))
    binding = session.get(PreferenceVideoGroup, identity.video_id, populate_existing=True)
    embedding_hash = hashlib.sha256(identity.mean_embedding or b"").hexdigest()
    known = session.get(PreferenceObservation, (identity_id, embedding_hash))
    if binding is not None and known is not None and known.group_id == binding.group_id:
        return root_group(session, binding.group_id)
    neighbors = set()
    vector = _decode(identity.mean_embedding)
    if vector is not None:
        rows = session.execute(select(PreferenceObservation.group_id, PreferenceObservation.embedding)
                               .where(PreferenceObservation.embedding.is_not(None))).all()
        for start in range(0, len(rows), 512):
            chunk = rows[start:start + 512]
            vectors = np.stack([np.frombuffer(row.embedding, dtype=np.float32) for row in chunk])
            for offset in np.flatnonzero(vectors @ vector >= SIMILARITY_THRESHOLD):
                neighbors.add(chunk[int(offset)].group_id)
    if binding is not None:
        neighbors.add(binding.group_id)
    if known is not None:
        neighbors.add(known.group_id)
    if neighbors:
        group = _merge(session, neighbors)
    else:
        group = PreferenceGroup(role=_role(generation["seed"], identity.video_id, prospective),
                                origin="prospective" if prospective else "historical", quarantined=0)
        session.add(group)
        session.flush()
    if not prospective and group.role == "fresh_test":
        group.quarantined = 1
        group.reason = "historical_neighbor"
        group.origin = "historical"
    if binding is None:
        session.add(PreferenceVideoGroup(video_id=identity.video_id, group_id=group.id))
    _remember(session, identity, group.id)
    session.flush()
    return group


def record_unblinded(session: Session, identity_id: int) -> None:
    if identity_id < 1 or session.get(KVSetting, GENERATION_KEY) is None:
        return
    group = assign(session, identity_id)
    if group.role == "fresh_test":
        group.quarantined = 1
        group.reason = "untracked_score_exposure"
        session.flush()


def reserve_regression(session: Session, identity_ids) -> None:
    if session.get(KVSetting, GENERATION_KEY) is None:
        return
    for identity_id in sorted(set(identity_ids)):
        group = assign(session, identity_id)
        if group.role != "regression":
            group.quarantined = 1
            group.reason = "legacy_blind_reservation"
            session.flush()


def synchronize_training_boundary(session: Session) -> None:
    if session.get(KVSetting, GENERATION_KEY) is None:
        return
    _lock(session)
    reserved = set(session.scalars(select(BlindAnnotationPair.left_identity_id)))
    reserved.update(session.scalars(select(BlindAnnotationPair.right_identity_id)))
    reserve_regression(session, reserved)
    unblinded = set(session.scalars(select(UserRating.identity_id).outerjoin(
        FeedbackEvent, FeedbackEvent.legacy_rating_id == UserRating.id)
        .where(FeedbackEvent.exposure_id.is_(None))))
    for winner, loser in session.execute(select(
            PairComparison.winner_identity_id, PairComparison.loser_identity_id).outerjoin(
                FeedbackEvent, FeedbackEvent.legacy_pair_id == PairComparison.id)
            .where(FeedbackEvent.exposure_id.is_(None))):
        unblinded.update((winner, loser))
    for identity_id in sorted(unblinded):
        if identity_id > 0 and session.get(FaceIdentity, identity_id) is not None:
            record_unblinded(session, identity_id)


def excluded_video_ids(session: Session) -> set[int]:
    aliases = group_aliases(session)
    blocked = set(consumed_roots(session, aliases))
    blocked.update(session.scalars(select(PreferenceGroup.id).where(
        (PreferenceGroup.role != "training") | (PreferenceGroup.quarantined != 0))))
    blocked.update(alias for alias, root in aliases.items() if root in blocked)
    return set(session.scalars(select(PreferenceVideoGroup.video_id).where(
        PreferenceVideoGroup.group_id.in_(blocked))))
