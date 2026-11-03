"""只读、可复现的偏好数值评估与分组清单，不读取图像资产。"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections import Counter, defaultdict

import numpy as np

PROTOCOL = "preference-offline-v1"
SEED = 20261023


def canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


class Groups:
    def __init__(self, members):
        self.parents = {member: member for member in members}

    def root(self, member):
        if self.parents[member] != member:
            self.parents[member] = self.root(self.parents[member])
        return self.parents[member]

    def join(self, left, right):
        left_root, right_root = self.root(left), self.root(right)
        self.parents[max(left_root, right_root)] = min(left_root, right_root)


def load_objects(connection: sqlite3.Connection, identity_ids: set[int]) -> dict:
    objects = {}
    ordered = sorted(identity_ids)
    for start in range(0, len(ordered), 500):
        chunk = ordered[start:start + 500]
        placeholders = ",".join("?" for _ in chunk)
        rows = connection.execute(
            "SELECT identity.id, identity.video_id, identity.rep_face_id, "
            "identity.n_samples, identity.mean_embedding, identity.occluded, "
            "score.base_score, score.base_model_version, face.quality_score "
            "FROM face_identity AS identity "
            "LEFT JOIN face_score AS score ON score.identity_id=identity.id "
            "LEFT JOIN face ON face.id=identity.rep_face_id "
            f"WHERE identity.id IN ({placeholders}) ORDER BY identity.id", chunk)
        for row in rows:
            embedding = row["mean_embedding"]
            record = dict(row)
            record["embedding_sha256"] = (hashlib.sha256(embedding).hexdigest()
                                           if embedding is not None else None)
            del record["mean_embedding"]
            for key in ("base_score", "quality_score"):
                if record[key] is not None and not math.isfinite(record[key]):
                    record[key] = None
            record["revision"] = digest(record)
            vector = (np.frombuffer(embedding, dtype=np.float32)
                      if embedding is not None and len(embedding) == 2048 else None)
            valid = vector is not None and bool(np.isfinite(vector).all())
            base = record["base_score"]
            record["feature"] = (np.concatenate([
                vector, np.array([0.5 if base is None else base / 100,
                                  record["quality_score"] or 0], dtype=np.float32)])
                if valid else None)
            objects[row["id"]] = record
    return objects


def correlated_groups(objects: dict, similarity_threshold: float = 0.75) -> tuple[dict, list]:
    if not 0 < similarity_threshold <= 1:
        raise ValueError("similarity threshold must be in (0, 1]")
    groups = Groups(objects)
    by_video = {}
    for identity_id, record in sorted(objects.items()):
        previous = by_video.setdefault(record["video_id"], identity_id)
        groups.join(previous, identity_id)
    valid = [identity_id for identity_id in sorted(objects)
             if objects[identity_id]["feature"] is not None
             and np.linalg.norm(objects[identity_id]["feature"][:512]) > 0]
    links = []
    if valid:
        vectors = np.stack([objects[identity_id]["feature"][:512] for identity_id in valid])
        vectors = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
        for start in range(0, len(valid), 256):
            similarities = vectors[start:start + 256] @ vectors.T
            for offset, other_index in np.argwhere(similarities >= similarity_threshold):
                index = start + int(offset)
                other_index = int(other_index)
                if other_index <= index:
                    continue
                left, right = valid[index], valid[other_index]
                if objects[left]["video_id"] == objects[right]["video_id"]:
                    continue
                groups.join(left, right)
                links.append({"left": left, "right": right,
                              "cosine": float(similarities[offset, other_index])})
    return {identity_id: groups.root(identity_id) for identity_id in sorted(objects)}, links


def paired_comparison(rows: list[dict], groups: dict, *,
                      draws: int = 2000, seed: int = SEED, confidence: float | None = None) -> dict:
    if confidence is not None and not 0 < confidence < 1:
        raise ValueError("confidence must be in (0, 1)")
    complete = [row for row in rows
                if row["personal_correct"] is not None and row["base_correct"] is not None]
    if not complete:
        return {"pairs": 0, "delta": None, "ci": None, "reason": "no_common_pairs"}
    connected = Groups(set(groups.values()))
    for row in complete:
        connected.join(groups[row["left"]], groups[row["right"]])
    clusters = defaultdict(list)
    for row in complete:
        clusters[connected.root(groups[row["left"]])].append(
            row["personal_correct"] - row["base_correct"])
    values = list(clusters.values())
    counts = np.array([len(cluster) for cluster in values])
    sums = np.array([sum(cluster) for cluster in values])
    result = {"pairs": len(complete), "delta": float(sums.sum() / counts.sum()),
              "clusters": len(values), "largest_cluster": int(counts.max()),
              "effective_clusters": float(counts.sum() ** 2 / np.square(counts).sum()),
              "ci": None, "reason": None,
              "method": "paired-connected-video-and-similarity-cluster-bootstrap",
              "seed": seed, "draws": draws}
    if len(values) < 8:
        result["reason"] = "fewer_than_8_independent_components"
        return result
    if result["effective_clusters"] < 8:
        result["reason"] = "insufficient_effective_components_due_to_cluster_imbalance"
        return result
    if draws < 100:
        raise ValueError("at least 100 bootstrap draws are required")
    generator = np.random.default_rng(seed)
    deltas = []
    for _ in range(draws):
        selection = generator.integers(0, len(values), len(values))
        deltas.append(float(sums[selection].sum() / counts[selection].sum()))
    tail = (1 - confidence) / 2 if confidence is not None else 0.025
    result["ci"] = np.quantile(deltas, [tail, 1 - tail]).tolist()
    if confidence is not None:
        result["confidence"] = confidence
    return result


def partition_manifest(objects: dict, groups: dict, reserved: set[int],
                       ratings: list[dict], pairs: list[dict], *,
                       validation_fraction: float = 0.2) -> dict:
    if not 0 < validation_fraction < 1:
        raise ValueError("validation fraction must be in (0, 1)")
    reserved_groups = {groups[identity_id] for identity_id in reserved if identity_id in groups}
    assignments = {}
    for identity_id, group in groups.items():
        bucket = int(digest([PROTOCOL, SEED, group])[:16], 16) / 2 ** 64
        assignments[identity_id] = (
            "regression" if group in reserved_groups else
            "validation" if bucket < validation_fraction else "training")
    partitions = {name: {"identity_ids": [], "score_rating_ids": [],
                         "thumbs_rating_ids": [], "pair_ids": []}
                  for name in ("training", "validation", "regression", "fresh_test")}
    for identity_id, name in assignments.items():
        partitions[name]["identity_ids"].append(identity_id)
    latest = {}
    for rating in sorted(ratings, key=lambda row: row["id"]):
        latest[rating["identity_id"], rating["rating_type"]] = rating
    excluded = Counter()
    for rating in latest.values():
        identity_id = rating["identity_id"]
        name = assignments.get(identity_id)
        if name not in ("training", "validation"):
            excluded["rating_reserved_or_missing_object"] += 1
            continue
        if objects[identity_id]["feature"] is None:
            excluded["rating_missing_feature"] += 1
            continue
        rating_type, value = rating["rating_type"], rating["rating_value"]
        valid_score = rating_type == "score" and value in {str(score) for score in range(1, 11)}
        valid_thumb = rating_type == "thumbs" and value in {"up", "down"}
        if valid_score or valid_thumb:
            key = "score_rating_ids" if valid_score else "thumbs_rating_ids"
            partitions[name][key].append(rating["id"])
        else:
            excluded["invalid_rating"] += 1
    for pair in pairs:
        winner, loser = pair["winner_identity_id"], pair["loser_identity_id"]
        name = assignments.get(winner)
        if winner == loser:
            excluded["self_pair"] += 1
        elif name not in ("training", "validation") or name != assignments.get(loser):
            excluded["pair_reserved_missing_or_cross_partition"] += 1
        elif objects[winner]["feature"] is None or objects[loser]["feature"] is None:
            excluded["pair_missing_feature"] += 1
        else:
            partitions[name]["pair_ids"].append(pair["id"])
    for partition in partitions.values():
        for values in partition.values():
            values.sort()
    return {"partitions": partitions, "excluded": dict(excluded),
            "validation_fraction": validation_fraction,
            "group_assignments": {str(identity_id): {"group": groups[identity_id], "split": name}
                                  for identity_id, name in assignments.items()},
            "fresh_test": {"status": "awaiting_future_feedback", "pairs": 0,
                           "reason": "historical_answers_are_not_fresh_test_data"},
            "training_transform_scope": "training partition only",
            "historical_validation_semantics": "retrospective-development-validation",
            "thumbs_destination": "shared-utility-binary-cross-entropy",
            "manifest_hash": digest(partitions)}


def audit_snapshot(connection: sqlite3.Connection, model: dict, *,
                   similarity_threshold: float = 0.75, near_gap: float = 10.0) -> dict:
    connection.row_factory = sqlite3.Row
    if not math.isfinite(near_gap) or near_gap <= 0:
        raise ValueError("near gap must be finite and positive")
    training = model.get("training_manifest") or {}
    trained_ids = set(training.get("identity_ids", []))
    blind = [dict(row) for row in connection.execute("SELECT * FROM blind_annotation_pair ORDER BY id")]
    ratings = [dict(row) for row in connection.execute("SELECT * FROM user_rating ORDER BY id")]
    comparisons = [dict(row) for row in connection.execute("SELECT * FROM pair_comparison ORDER BY id")]
    reserved = {pair[key] for pair in blind for key in ("left_identity_id", "right_identity_id")}
    target_ids = (reserved | trained_ids | {rating["identity_id"] for rating in ratings}
                  | {pair[key] for pair in comparisons for key in
                     ("winner_identity_id", "loser_identity_id")})
    objects = load_objects(connection, target_ids)
    groups, links = correlated_groups(objects, similarity_threshold)
    raw = {}
    for identity_id, record in objects.items():
        feature = record["feature"]
        if feature is not None:
            normalized = np.clip((feature - model["x_mean"]) /
                                 np.maximum(model["x_std"], 1e-6), -10, 10)
            value = float(model["w"] @ normalized + model["b"])
            if math.isfinite(value):
                raw[identity_id] = value
    predictions = []
    answered = [pair for pair in blind if pair["status"] == "answered"
                and pair["answer"] in ("prefer_left", "prefer_right")]
    evaluation_ids = {pair[key] for pair in answered for key in
                      ("left_identity_id", "right_identity_id")}
    for pair in answered:
        left, right = pair["left_identity_id"], pair["right_identity_id"]
        winner = left if pair["answer"] == "prefer_left" else right
        left_base = objects.get(left, {}).get("base_score")
        right_base = objects.get(right, {}).get("base_score")
        valid_base = left_base is not None and right_base is not None
        valid_personal = left in raw and right in raw
        predictions.append({
            "pair_id": pair["id"], "left": left, "right": right, "winner": winner,
            "answered_at": pair["answered_at"],
            "left_revision": objects.get(left, {}).get("revision"),
            "right_revision": objects.get(right, {}).get("revision"),
            "personal_margin": raw[left] - raw[right] if valid_personal else None,
            "base_margin": left_base - right_base if valid_base else None,
            "personal_correct": int((left if raw[left] > raw[right] else right) == winner)
                if valid_personal else None,
            "base_correct": int((left if left_base > right_base else right) == winner)
                if valid_base else None,
            "stratum": ("near" if abs(left_base - right_base) < near_gap else "far")
                if valid_base else "missing_base",
        })
    metrics = {}
    for name in ("personal", "base"):
        correct = [row[f"{name}_correct"] for row in predictions
                   if row[f"{name}_correct"] is not None]
        metrics[name] = {"correct": sum(correct), "pairs": len(correct),
                         "missing": len(predictions) - len(correct),
                         "accuracy": sum(correct) / len(correct) if correct else None,
                         "ties": sum(row[f"{name}_margin"] == 0 for row in predictions)}
    trained_videos = {objects[identity_id]["video_id"] for identity_id in trained_ids & objects.keys()}
    evaluation_videos = {objects[identity_id]["video_id"] for identity_id in evaluation_ids & objects.keys()}
    cross_links = [link for link in links if
                   (link["left"] in trained_ids and link["right"] in evaluation_ids)
                   or (link["right"] in trained_ids and link["left"] in evaluation_ids)]
    dataset = connection.execute("SELECT value FROM kv_setting WHERE key='training_dataset_id'").fetchone()
    dataset_matches = bool(dataset and training.get("dataset_id") == json.loads(dataset[0]))
    manifests = partition_manifest(objects, groups, reserved, ratings, comparisons)
    metadata = [{key: value for key, value in record.items() if key != "feature"}
                for _, record in sorted(objects.items())]
    report = {
        "protocol": PROTOCOL, "model_hash": model["model_hash"],
        "configuration": {"seed": SEED, "similarity_threshold": similarity_threshold,
                          "near_gap": near_gap, "near_gap_semantics": "exploratory-regression-stratum",
                          "tie_policy": "legacy-v2-right-on-tie",
                          "missing_base_policy": "report-missing-never-impute-for-baseline"},
        "training_manifest": training, "objects": metadata,
        "feedback": {"ratings": ratings, "pairs": comparisons},
        "feedback_revision": digest({"ratings": ratings, "pairs": comparisons}),
        "missing_object_ids": sorted(target_ids - objects.keys()),
        "input_revision": digest(metadata), "predictions": predictions, "metrics": metrics,
        "comparison": {name: paired_comparison(
            predictions if name == "overall" else
            [row for row in predictions if row["stratum"] == name], groups)
                       for name in ("overall", "near", "far")},
        "isolation": {"dataset_matches": dataset_matches,
                      "identity_overlap": sorted(trained_ids & evaluation_ids),
                      "video_overlap": sorted(trained_videos & evaluation_videos),
                      "suspected_cross_video_links": cross_links,
                      "similarity_is_identity_truth": False,
                      "regression_is_fresh_test": False},
        "excluded_blind_answers": dict(Counter(
            pair["answer"] or pair["status"] for pair in blind if pair not in answered)),
        "splits": manifests,
    }
    report["report_hash"] = digest(report)
    return report
