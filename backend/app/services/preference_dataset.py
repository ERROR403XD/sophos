"""将保留的反馈事件转为用途隔离的共享目标，不读取留出答案选参数。"""
from __future__ import annotations

from collections import Counter

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (Face, FaceIdentity, FaceScore, FeedbackEvent, PairComparison,
                           PreferenceExposure, PreferenceGroup, PreferenceVideoGroup, UserRating)
from app.services import (personalizer, preference_learning, preference_partitions,
                          preference_protocol, scoring_inputs)

ROLES = ("training", "validation", "regression", "fresh_test")


def build(session: Session, models_dir) -> dict:
    generation = preference_partitions.initialize(session, models_dir)
    preference_partitions.synchronize_training_boundary(session)
    ratings = list(session.scalars(select(UserRating).order_by(UserRating.id)))
    pairs = list(session.scalars(select(PairComparison).order_by(PairComparison.id)))
    events = list(session.scalars(select(FeedbackEvent).order_by(FeedbackEvent.id)))
    exposures = {exposure.id: exposure for exposure in session.scalars(select(PreferenceExposure))}
    replaced = {event.replaces_event_id for event in events if event.replaces_event_id is not None}
    rating_events = {event.legacy_rating_id: event for event in events if event.legacy_rating_id is not None}
    pair_events = {event.legacy_pair_id: event for event in events if event.legacy_pair_id is not None}
    ties = [event for event in events if event.event_type == "tie" and event.id not in replaced
            and event.exposure_id in exposures and not exposures[event.exposure_id].undone_at]
    identifiers = {rating.identity_id for rating in ratings}
    for pair in pairs:
        identifiers.update((pair.winner_identity_id, pair.loser_identity_id))
    for event in ties:
        exposure = exposures[event.exposure_id]
        identifiers.update((exposure.left_identity_id, exposure.right_identity_id))
    identifiers = sorted(identifier for identifier in identifiers if identifier is not None and identifier > 0)
    for identifier in identifiers:
        if session.get(FaceIdentity, identifier) is not None:
            preference_partitions.assign(session, identifier, generation=generation)
    aliases = preference_partitions.group_aliases(session)
    consumed = preference_partitions.consumed_roots(session, aliases)
    objects = {}
    for start in range(0, len(identifiers), 500):
        rows = session.execute(select(FaceIdentity, FaceScore, Face.quality_score, PreferenceGroup)
            .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id)
            .outerjoin(Face, Face.id == FaceIdentity.rep_face_id)
            .join(PreferenceVideoGroup, PreferenceVideoGroup.video_id == FaceIdentity.video_id)
            .join(PreferenceGroup, PreferenceGroup.id == PreferenceVideoGroup.group_id)
            .where(FaceIdentity.id.in_(identifiers[start:start + 500])))
        for identity, score, quality, group in rows:
            if group.id in aliases:
                group = session.get(PreferenceGroup, aliases[group.id])
            values = scoring_inputs.feature(identity, score, quality, preference_learning.FEATURE_DIM)
            if values is not None and not 0 <= values[512] <= 1:
                values = None
            objects[identity.id] = {"feature": values, "group_id": group.id, "role": group.role,
                                    "quarantined": bool(group.quarantined), "origin": group.origin,
                                    "base_score": score.base_score if score else None,
                                    "revision": scoring_inputs.revision(identity, score, quality)}
    labels = {role: {"pairs": [], "thumbs": [], "scores": []} for role in ROLES}
    excluded = Counter()

    def destination(identity_ids, event):
        exposure = exposures.get(event.exposure_id) if event is not None else None
        records = [objects.get(identifier) for identifier in identity_ids]
        if any(record is None for record in records):
            reason = "fresh_test_missing_identity" if exposure and exposure.role == "fresh_test" else "missing_identity_or_feature"
            excluded[reason] += 1
            return None
        if any(record["quarantined"] for record in records):
            excluded["quarantined"] += 1
            return None
        roles = {record["role"] for record in records}
        if len(roles) != 1 or not roles <= set(ROLES):
            excluded["cross_partition"] += 1
            return None
        role = next(iter(roles))
        if role == "training" and any(record["group_id"] in consumed for record in records):
            excluded["previously_tested_group"] += 1
            return None
        if event is not None and event.id in replaced:
            excluded["undone"] += 1
            return None
        if exposure is not None and (exposure.undone_at or exposure.role != role):
            excluded["exposure_state_changed"] += 1
            return None
        if role == "fresh_test" and (exposure is None or exposure.score_exposure
                or exposure.source != "random" or any(record["origin"] != "prospective" for record in records)):
            excluded["not_random_prospective_blind_feedback"] += 1
            return None
        if role == "fresh_test":
            bound = {exposure.left_identity_id: exposure.left_group_id,
                     exposure.right_identity_id: exposure.right_group_id}
            if any(i not in bound or aliases.get(bound[i], bound[i]) != objects[i]["group_id"]
                   for i in identity_ids):
                excluded["exposure_group_changed"] += 1
                return None
            if len(identity_ids) == 2 and event.legacy_pair_id is not None:
                winner = {"prefer_left": exposure.left_identity_id,
                          "prefer_right": exposure.right_identity_id}.get(exposure.answer)
                if winner != identity_ids[0]:
                    excluded["exposure_answer_mismatch"] += 1
                    return None
        if any(record["feature"] is None for record in records):
            excluded[f"{role}_missing_feature"] += 1
            return None
        return role

    latest = {}
    for rating in ratings:
        latest[rating.identity_id, rating.rating_type] = rating
    for rating in latest.values():
        event = rating_events.get(rating.id)
        role = destination([rating.identity_id], event)
        if role is None:
            continue
        if rating.rating_type == "thumbs" and rating.rating_value in ("up", "down"):
            name, target = "thumbs", float(rating.rating_value == "up")
        elif rating.rating_type == "score":
            try:
                value = int(rating.rating_value)
            except (ValueError, TypeError):
                excluded["invalid_numeric_score"] += 1
                continue
            if not 1 <= value <= 10:
                excluded["invalid_numeric_score"] += 1
                continue
            name, target = "scores", (value - 1) / 9.0
        else:
            excluded["unsupported_rating"] += 1
            continue
        labels[role][name].append({"identity_ids": [rating.identity_id], "target": target,
            "rating_id": rating.id, "event_id": event.id if event else None,
            "exposure_id": event.exposure_id if event else None,
            "source": event.source if event else "legacy"})
    for pair in pairs:
        event = pair_events.get(pair.id)
        identity_ids = [pair.winner_identity_id, pair.loser_identity_id]
        role = destination(identity_ids, event)
        if role is None:
            continue
        if identity_ids[0] == identity_ids[1]:
            excluded["self_pair"] += 1
            continue
        labels[role]["pairs"].append({"identity_ids": identity_ids, "target": 1.0,
            "pair_id": pair.id, "event_id": event.id if event else None,
            "exposure_id": event.exposure_id if event else None,
            "source": event.source if event else "legacy"})
    for event in ties:
        exposure = exposures[event.exposure_id]
        identity_ids = [exposure.left_identity_id, exposure.right_identity_id]
        role = destination(identity_ids, event)
        if role is not None:
            labels[role]["pairs"].append({"identity_ids": identity_ids, "target": 0.5,
                "event_id": event.id, "exposure_id": exposure.id, "source": event.source})
    datasets = {}
    for role in ROLES:
        used = sorted({identifier for samples in labels[role].values()
                       for sample in samples for identifier in sample["identity_ids"]})
        positions = {identifier: index for index, identifier in enumerate(used)}
        dataset = {"features": np.stack([objects[identifier]["feature"] for identifier in used])
                   if used else np.empty((0, preference_learning.FEATURE_DIM)),
                   "identity_ids": used, "group_ids": [objects[identifier]["group_id"] for identifier in used],
                   "base_scores": [objects[identifier]["base_score"] for identifier in used]}
        for name, columns in (("pairs", 4), ("thumbs", 3), ("scores", 3)):
            samples = []
            for sample in labels[role][name]:
                sample_weight = 0.5 if name == "pairs" and sample["target"] == 0.5 else 1.0
                samples.append([positions[identifier] for identifier in sample["identity_ids"]]
                               + [sample["target"], sample_weight])
            dataset[name] = np.asarray(samples, dtype=np.float64).reshape(-1, columns)
        manifest = {"schema": "shared-feedback-partition-v1", "role": role,
                    "identity_ids": used, "group_ids": dataset["group_ids"],
                    "input_revisions": {str(identifier): objects[identifier]["revision"] for identifier in used},
                    "labels": labels[role], "generation": generation,
                    "labels_are_negative_when_missing": False}
        manifest["hash"] = preference_protocol.digest(manifest)
        dataset["manifest"] = manifest
        datasets[role] = dataset
    dataset_id = personalizer.dataset_id(session)
    return {"partitions": datasets, "dataset_id": dataset_id, "generation": generation,
            "excluded": dict(excluded),
            "revision": preference_protocol.digest({role: data["manifest"]["hash"] for role, data in datasets.items()})}
