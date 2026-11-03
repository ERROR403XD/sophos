"""T5 离线稳健聚合与视频去重策略；不改变在线发布分数。"""
from __future__ import annotations

import numpy as np


def aggregate(observations: list[dict]) -> dict:
    if not observations:
        raise ValueError("no observations to aggregate")
    unique = []
    seen_pixels = set()
    seen_times = set()
    shape = np.asarray(observations[0]["feature"]).shape
    for observation in observations:
        feature = np.asarray(observation["feature"], dtype=np.float64)
        if feature.ndim != 1 or feature.shape != shape or not np.isfinite(feature).all():
            raise ValueError("invalid observation feature")
        timestamp = float(observation["timestamp_sec"])
        if not np.isfinite(timestamp):
            raise ValueError("invalid observation timestamp")
        if observation["pixel_hash"] in seen_pixels or timestamp in seen_times:
            continue
        unique.append({**observation, "feature": feature})
        seen_pixels.add(observation["pixel_hash"])
        seen_times.add(timestamp)
    values = np.stack([observation["feature"] for observation in unique])
    center = np.median(values, axis=0)
    distances = np.linalg.norm(values - center, axis=1)
    return {"feature": center, "method": "single_frame" if len(unique) == 1 else "coordinate_median",
            "count": len(unique), "duplicates": len(observations) - len(unique),
            "observation_ids": [observation["observation_id"] for observation in unique],
            "timestamps": [float(observation["timestamp_sec"]) for observation in unique],
            "dispersion_l2_median": float(np.median(distances)),
            "dispersion_l2_max": float(np.max(distances))}


def person_exposure(embedding: np.ndarray, training_embeddings: np.ndarray, threshold: float = .75) -> dict:
    values = np.asarray(embedding, dtype=np.float64)
    training = np.asarray(training_embeddings, dtype=np.float64)
    if values.shape != (512,) or training.ndim != 2 or training.shape[1] != 512:
        raise ValueError("invalid identification feature shape")
    if not np.isfinite(values).all() or not np.isfinite(training).all() or np.linalg.norm(values) <= 0:
        raise ValueError("invalid identification feature")
    norms = np.linalg.norm(training, axis=1)
    if np.any(norms <= 0):
        raise ValueError("invalid training identification feature")
    maximum = float(np.max((training @ values) / (norms * np.linalg.norm(values)))) if len(training) else None
    return {"stratum": "seen_person_proxy" if maximum is not None and maximum >= threshold else "unseen_person_proxy",
            "maximum_training_cosine": maximum, "threshold": threshold,
            "verified_person_identity": False}


def video_topk(identities: list[dict], topk: int = 3, *, deduplicate: bool = False,
               threshold: float = .75) -> dict:
    if topk < 1:
        raise ValueError("topk must be positive")
    if any(not np.isfinite(identity["score"]) for identity in identities):
        raise ValueError("video input score missing or invalid")
    groups = []
    for identity in sorted(identities, key=lambda item: item["identity_id"]):
        vector = identity.get("embedding")
        vector = np.asarray(vector, dtype=np.float64) if vector is not None else None
        valid = vector is not None and vector.shape == (512,) and np.isfinite(vector).all() and np.linalg.norm(vector) > 0
        unit = vector / np.linalg.norm(vector) if valid else None
        target = None
        if deduplicate and unit is not None:
            for group in groups:
                if all(member["unit"] is not None and float(unit @ member["unit"]) >= threshold for member in group):
                    target = group
                    break
        if target is None:
            target = []
            groups.append(target)
        target.append({"identity_id": identity["identity_id"], "score": float(identity["score"]), "unit": unit})
    representatives = [max(group, key=lambda item: (item["score"], -item["identity_id"])) for group in groups]
    selected = sorted(representatives, key=lambda item: (-item["score"], item["identity_id"]))[:topk]
    return {"score": float(np.mean([item["score"] for item in selected])) if selected else None,
            "identity_count": len(identities), "distinct_proxy_count": len(groups),
            "selected_identity_ids": [item["identity_id"] for item in selected],
            "groups": [[item["identity_id"] for item in group] for group in groups],
            "topk": topk, "deduplicate": deduplicate, "threshold": threshold}


def heldout_ranking_metrics(ranked_ids: list[int], relevance: dict[int, float],
                           expected_pool: set[int], *, topk: int = 10, independent_groups: int = 0) -> dict:
    if len(ranked_ids) != len(set(ranked_ids)) or set(ranked_ids) != expected_pool:
        raise ValueError("ranking must cover the complete fixed candidate pool")
    missing = sorted(expected_pool - set(relevance))
    if missing or len(expected_pool) < 20 or independent_groups < 12:
        return {"status": "not_estimable", "pool_size": len(expected_pool), "missing_labels": len(missing),
                "independent_groups": independent_groups,
                "reason": "requires complete heldout relevance, at least 20 candidates and 12 independent groups",
                "unrated_items_are_negative": False, "ndcg": None, "topk_like_rate": None}
    values = np.asarray([relevance[identifier] for identifier in ranked_ids], dtype=np.float64)
    if not np.isfinite(values).all() or np.any(values < 0) or np.any(values > 1):
        raise ValueError("relevance must be in [0,1]")
    count = min(topk, len(values))
    discounts = np.log2(np.arange(2, count + 2))
    ideal = float(np.sum((2 ** np.sort(values)[::-1][:count] - 1) / discounts))
    return {"status": "ready" if ideal > 0 else "no_positive_relevance", "pool_size": len(values),
            "ndcg": float(np.sum((2 ** values[:count] - 1) / discounts) / ideal) if ideal else None,
            "topk_like_rate": float(values[:count].mean()) if set(values) <= {0, 1} else None,
            "unrated_items_are_negative": False}
