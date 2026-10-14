"""S4 independent preference evaluation over frozen blind pairs."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import (BlindAnnotationPair, Face, FaceIdentity, FaceScore,
                           PairComparison, PreferenceEvaluationResult,
                           PreferenceEvaluationRun, UserRating, Video)
from app.services import feature_cache, personalizer

EVALUATION_VERSION = "preference-eval-v2"
MIN_RECOMMENDED_PAIRS = 300
MIN_TRAINING_SAMPLES = 8
LR = 0.05
ITERS = 600
L2 = 1e-4


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _normalizer(model: dict) -> object:
    x_mean = np.asarray(model["x_mean"], dtype=np.float32)
    x_std = np.maximum(np.asarray(model["x_std"], dtype=np.float32), 1e-6)

    def normalize(feature: np.ndarray) -> np.ndarray:
        return np.clip((feature - x_mean) / x_std, -10.0, 10.0)

    return normalize


def _features(session: Session,
              identity_ids: set[int]) -> dict[int, tuple[float, float]]:
    if not identity_ids:
        return {}
    rows = session.execute(
        select(FaceIdentity.id, FaceScore.base_score, Face.quality_score)
        .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id)
        .outerjoin(Face, Face.id == FaceIdentity.rep_face_id)
        .where(FaceIdentity.id.in_(identity_ids))).all()
    return {
        identity_id: (
            (base_score if base_score is not None else 50.0) / 100.0,
            quality_score if quality_score is not None else 0.0)
        for identity_id, base_score, quality_score in rows
    }


def _strata(session: Session, identity_ids: set[int]) -> dict[int, str]:
    if not identity_ids:
        return {}
    rated_exists = select(UserRating.id).where(
        UserRating.identity_id == FaceIdentity.id).exists()
    rows = session.execute(
        select(FaceIdentity.id, FaceScore.base_score, Face.quality_score,
               Video.dir_path, rated_exists)
        .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id)
        .outerjoin(Face, Face.id == FaceIdentity.rep_face_id)
        .outerjoin(Video, Video.id == FaceIdentity.video_id)
        .where(FaceIdentity.id.in_(identity_ids))).all()

    def score_bucket(value: float | None) -> str:
        if value is None:
            return "missing"
        if value < 35:
            return "low"
        if value < 65:
            return "mid"
        return "high"

    def quality_bucket(value: float | None) -> str:
        if value is None:
            return "missing"
        if value < 0.35:
            return "low"
        if value < 0.60:
            return "mid"
        return "high"

    return {
        identity_id: (
            f"base={score_bucket(base_score)};quality={quality_bucket(quality)};"
            f"coverage={'rated' if rated else 'unrated'};"
            f"source={hashlib.sha256((dir_path or 'missing').encode()).hexdigest()[:8]}")
        for identity_id, base_score, quality, dir_path, rated in rows
    }


def _stratum(pair: BlindAnnotationPair, strata: dict[int, str]) -> str:
    left = strata.get(pair.left_identity_id, "missing")
    right = strata.get(pair.right_identity_id, "missing")
    left_base = left.split(";", 1)[0]
    right_base = right.split(";", 1)[0]
    if left_base == right_base:
        return f"same-base/{left_base.removeprefix('base=')}"
    return (f"mixed-base/{min(left_base, right_base).removeprefix('base=')}"
            f"-{max(left_base, right_base).removeprefix('base=')}")


def _winner_identity(pair: BlindAnnotationPair) -> int | None:
    if pair.answer == "prefer_left":
        return pair.left_identity_id
    if pair.answer == "prefer_right":
        return pair.right_identity_id
    return None


def _training_pairs(session: Session, pair_cutoff: int) -> list[tuple[int, int]]:
    evaluation_ids = set()
    for pair in session.execute(
            select(BlindAnnotationPair)
            .where(BlindAnnotationPair.id <= pair_cutoff)).scalars():
        evaluation_ids.update((pair.left_identity_id, pair.right_identity_id))
    result = []
    for winner, loser in session.execute(
            select(PairComparison.winner_identity_id,
                   PairComparison.loser_identity_id)
            .order_by(PairComparison.id)).all():
        if winner not in evaluation_ids and loser not in evaluation_ids:
            result.append((winner, loser))
    return result


def _usable_training_pairs(train_pairs: list[tuple[int, int]],
                           feature_map: dict[int, np.ndarray]) -> list[tuple[int, int]]:
    return [(winner, loser) for winner, loser in train_pairs
            if winner in feature_map and loser in feature_map]


def _decode_embedding(embedding: bytes | None) -> np.ndarray | None:
    if embedding is None or len(embedding) != 512 * 4:
        return None
    feature = np.frombuffer(embedding, dtype=np.float32)
    if not np.isfinite(feature).all():
        return None
    return feature


def _current_model_feature(session: Session,
                           identity_ids: set[int]) -> dict[int, np.ndarray]:
    result: dict[int, np.ndarray] = {}
    if not identity_ids:
        return result
    features = _features(session, identity_ids)
    rows = session.execute(
        select(FaceIdentity.id, FaceIdentity.mean_embedding)
        .where(FaceIdentity.id.in_(identity_ids))).all()
    for identity_id, embedding in rows:
        decoded = _decode_embedding(embedding)
        base, quality = features.get(identity_id, (0.5, 0.0))
        if decoded is None:
            continue
        result[identity_id] = np.concatenate(
            [decoded, np.asarray([base, quality], dtype=np.float32)])
    return result


def _blocked_reason(train_pairs: list[tuple[int, int]],
                    feature_map: dict[int, np.ndarray], feature_set: str) -> str:
    usable_count = len(_usable_training_pairs(train_pairs, feature_map))
    if len(train_pairs) < MIN_TRAINING_SAMPLES:
        return f"fewer than {MIN_TRAINING_SAMPLES} isolated training pairs"
    if not feature_map:
        return f"{feature_set} features are not available"
    return (f"fewer than {MIN_TRAINING_SAMPLES} isolated training pairs "
            f"with complete {feature_set} features")


def _train_linear_head(
        train_pairs: list[tuple[int, int]], feature_map: dict[int, np.ndarray],
        identities: set[int]) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    usable = _usable_training_pairs(train_pairs, feature_map)
    if len(usable) < MIN_TRAINING_SAMPLES:
        return None
    pooled = np.stack([feature_map[i] for pair in usable for i in pair])
    if len({vector.shape for vector in pooled}) != 1 or not np.isfinite(pooled).all():
        return None
    mean = pooled.mean(axis=0)
    std = np.maximum(pooled.std(axis=0), 1e-6)

    def norm(value):
        return np.clip((value - mean) / std, -10.0, 10.0)

    differences = np.stack([norm(feature_map[winner]) - norm(feature_map[loser])
                            for winner, loser in usable]).astype(np.float32)
    targets = np.ones(len(usable), dtype=np.float32)
    weights = np.zeros(differences.shape[1], dtype=np.float32)
    for _ in range(ITERS):
        margin = np.clip(differences @ weights, -30.0, 30.0)
        gradient = (L2 * weights + (
            -(targets / (len(targets) * (1.0 + np.exp(margin))))[:, None]
            * differences).sum(axis=0))
        norm = float(np.linalg.norm(gradient))
        if norm > 2.0:
            gradient *= 2.0 / norm
        weights -= LR * gradient.astype(np.float32)
    return weights, mean.astype(np.float32), std.astype(np.float32)


def _evaluate_pairs(pairs: list[BlindAnnotationPair],
                    feature_map: dict[int, np.ndarray],
                    head: tuple[np.ndarray, np.ndarray, np.ndarray]) -> tuple[int, int, int]:
    weights, mean, std = head
    total = correct = missing = 0
    for pair in pairs:
        left = feature_map.get(pair.left_identity_id)
        right = feature_map.get(pair.right_identity_id)
        if left is None or right is None:
            missing += 1
            continue
        left_score = weights @ np.clip((left - mean) / std, -10.0, 10.0)
        right_score = weights @ np.clip((right - mean) / std, -10.0, 10.0)
        winner = _winner_identity(pair)
        predicted = (pair.left_identity_id if left_score > right_score
                     else pair.right_identity_id)
        total += 1
        correct += int(predicted == winner)
    return total, correct, missing


def _stratified_results(pairs: list[BlindAnnotationPair],
                        strata: dict[int, str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for pair in pairs:
        stratum = _stratum(pair, strata)
        counts[stratum] = counts.get(stratum, 0) + 1
    return counts


def _wilson_interval(correct: int, total: int) -> tuple[float, float] | None:
    if total <= 0:
        return None
    z = 1.959963984540054
    proportion = correct / total
    denominator = 1 + z * z / total
    center = (proportion + z * z / (2 * total)) / denominator
    margin = (z * math.sqrt(
        proportion * (1 - proportion) / total + z * z / (4 * total * total))
        / denominator)
    return max(0.0, center - margin), min(1.0, center + margin)


def _pair_cutoff(session: Session) -> int:
    return session.execute(select(func.max(BlindAnnotationPair.id))).scalar_one() or 0


def _input_revision(session: Session, pair_cutoff: int) -> str:
    payload = {
        "blind_pair_count": session.execute(
            select(func.count()).select_from(BlindAnnotationPair)
            .where(BlindAnnotationPair.id <= pair_cutoff)).scalar_one(),
        "answered_pair_count": session.execute(
            select(func.count()).select_from(BlindAnnotationPair)
            .where(BlindAnnotationPair.id <= pair_cutoff,
                   BlindAnnotationPair.status != "pending")).scalar_one(),
        "max_user_rating_id": session.execute(
            select(func.max(UserRating.id))).scalar_one() or 0,
    }
    return "v1:" + hashlib.sha256(_json(payload).encode()).hexdigest()


def _isolation(model: dict, session: Session, pairs: list) -> dict:
    manifest = model.get("training_manifest")
    if not isinstance(manifest, dict) or manifest.get("schema") != "training-objects-v1":
        return {"verified": False, "reason": "缺少可验证的训练对象清单，请重新训练"}
    if manifest.get("dataset_id") != personalizer.dataset_id(session):
        return {"verified": False, "reason": "训练数据集与当前库不同，无法证明评估隔离"}
    trained = manifest.get("identity_ids")
    if not isinstance(trained, list) or any(type(i) is not int for i in trained):
        return {"verified": False, "reason": "训练对象清单无效"}
    evaluated = {i for pair in pairs for i in (pair.left_identity_id, pair.right_identity_id)}
    overlap = evaluated.intersection(trained)
    return {"verified": not overlap, "overlap_identity_count": len(overlap),
            "training_identity_count": len(trained),
            "reason": "盲测对象与该模型训练对象重叠，请保留盲测批次后重新训练" if overlap else None}


def require_activation_evaluation(session: Session, version: str, model_hash: str,
                                  evaluation_run_id: int) -> None:
    evaluation = session.get(PreferenceEvaluationRun, evaluation_run_id, populate_existing=True)
    if (evaluation is None or evaluation.status != "ready"
            or evaluation.evaluation_version != EVALUATION_VERSION
            or evaluation.model_version != version or evaluation.model_hash != model_hash):
        raise ValueError("启用需要当前评估规范下、同版本同模型哈希的有效独立评估")
    manifest = json.loads(evaluation.manifest or "{}")
    e0 = session.execute(select(PreferenceEvaluationResult).where(
        PreferenceEvaluationResult.run_id == evaluation.id,
        PreferenceEvaluationResult.experiment == "E0")).scalar_one_or_none()
    if (not manifest.get("isolation", {}).get("verified") or e0 is None
            or e0.status != "ready" or e0.pair_count <= 0
            or e0.accuracy is None or not math.isfinite(e0.accuracy)
            or not 0 <= e0.accuracy <= 1):
        raise ValueError("启用需要训练隔离已验证且至少包含一对有效样本的 E0 评估")


def evaluate_model(session: Session, models_dir: Path,
                   model_version: str | None = None) -> PreferenceEvaluationRun:
    active_version = model_version or personalizer.active_version(session)
    if active_version is None:
        raise ValueError("no personal model is active; pass model_version explicitly")
    personalizer.version_exists(models_dir, active_version)
    model = personalizer._load(models_dir, active_version)
    pair_cutoff = _pair_cutoff(session)
    pairs = session.execute(
        select(BlindAnnotationPair)
        .where(BlindAnnotationPair.id <= pair_cutoff)
        .order_by(BlindAnnotationPair.id)).scalars().all()
    answered = [pair for pair in pairs if pair.status == "answered"
                and _winner_identity(pair) is not None]
    isolation = _isolation(model, session, answered)
    strata = _strata(session, {identity_id for pair in answered for identity_id in (
        pair.left_identity_id, pair.right_identity_id)})
    features = _features(
        session, {identity_id for pair in answered for identity_id in (
            pair.left_identity_id, pair.right_identity_id)})
    normalize = _normalizer(model)
    embeddings = _current_model_feature(
        session, {identity_id for pair in answered for identity_id in (
            pair.left_identity_id, pair.right_identity_id)})
    model_results: list[tuple[str, int, int, int, str]] = []

    e0_correct = e0_total = e0_missing = 0
    for pair in answered:
        left = features.get(pair.left_identity_id)
        right = features.get(pair.right_identity_id)
        left_feature = embeddings.get(pair.left_identity_id)
        right_feature = embeddings.get(pair.right_identity_id)
        if left_feature is None or right_feature is None:
            e0_missing += 1
            continue
        left_score = float(model["w"] @ normalize(left_feature) + model["b"])
        right_score = float(model["w"] @ normalize(right_feature) + model["b"])
        if not math.isfinite(left_score) or not math.isfinite(right_score):
            e0_missing += 1
            continue
        winner = _winner_identity(pair)
        predicted = (pair.left_identity_id if left_score > right_score
                     else pair.right_identity_id)
        e0_total += 1
        e0_correct += int(predicted == winner)
    model_results.append(("E0", e0_total, e0_correct, e0_missing,
                          _json({"feature_set": "current-514-linear-head",
                                 "reason": isolation.get("reason") or (
                                     "没有有效的 E0 偏好样本" if not e0_total else None)})))

    e1_correct = e1_total = e1_missing = 0
    for pair in answered:
        left = features.get(pair.left_identity_id)
        right = features.get(pair.right_identity_id)
        if left is None or right is None:
            e1_missing += 1
            continue
        winner = _winner_identity(pair)
        predicted = (pair.left_identity_id if left[0] > right[0]
                     else pair.right_identity_id)
        e1_total += 1
        e1_correct += int(predicted == winner)
    model_results.append(("E1", e1_total, e1_correct, e1_missing,
                          _json({"feature_set": "base-score-only"})))

    scut_features = feature_cache.latest_ready_features(session)
    train_pairs = _training_pairs(session, pair_cutoff)
    identity_ids = ({identity_id for pair in answered for identity_id in (
        pair.left_identity_id, pair.right_identity_id)}
        | {identity_id for pair in train_pairs for identity_id in pair})
    embedding_features = {
        identity_id: decoded
        for identity_id, embedding in session.execute(
            select(FaceIdentity.id, FaceIdentity.mean_embedding)
            .where(FaceIdentity.id.in_(identity_ids))).all()
        if (decoded := _decode_embedding(embedding)) is not None
    } if identity_ids else {}
    e2_head = _train_linear_head(train_pairs, embedding_features, identity_ids)
    e3_head = _train_linear_head(train_pairs, scut_features, identity_ids)
    e4_features = {
        identity_id: np.concatenate([
            embedding_features[identity_id], scut_features[identity_id]])
        for identity_id in identity_ids
        if identity_id in embedding_features and identity_id in scut_features}
    e4_head = _train_linear_head(train_pairs, e4_features, identity_ids)
    blocked_reasons = {}
    run = PreferenceEvaluationRun(
        evaluation_version=EVALUATION_VERSION,
        model_version=active_version,
        model_hash=model["model_hash"],
        pair_cutoff_id=pair_cutoff,
        input_revision=_input_revision(session, pair_cutoff),
        manifest=_json({
            "answered_pair_count": len(answered),
            "excluded_answers": {
                "tie": sum(pair.answer == "tie" for pair in pairs),
                "unclear": sum(pair.answer == "unclear" for pair in pairs),
                "skip": sum(pair.answer == "skip" for pair in pairs),
            },
            "score_exposure": False,
            "recommended_min_pairs": MIN_RECOMMENDED_PAIRS,
            "result_semantics": ("independent-pair-accuracy" if isolation["verified"]
                                 else "unverified-pair-accuracy"),
            "isolation": {
                **isolation,
                "training_sample_count": len(train_pairs),
                "minimum_training_samples": MIN_TRAINING_SAMPLES,
                "training_pairs_with_complete_features": {
                    "E2": len(_usable_training_pairs(train_pairs, embedding_features)),
                    "E3": len(_usable_training_pairs(train_pairs, scut_features)),
                    "E4": len(_usable_training_pairs(train_pairs, e4_features)),
                },
            },
            "stratified_pair_counts": _stratified_results(answered, strata),
        }),
        status="ready" if isolation["verified"] and e0_total > 0 else "blocked")
    session.add(run)
    session.flush()
    for experiment, total, correct, missing, detail in model_results:
        interval = _wilson_interval(correct, total)
        session.add(PreferenceEvaluationResult(
            run_id=run.id, experiment=experiment,
            status=("blocked" if total == 0 or (experiment == "E0" and not isolation["verified"])
                    else "ready"),
            pair_count=total, correct_count=correct, missing_count=missing,
            accuracy=round(correct / total, 4) if total else None,
            ci_low=None if interval is None else round(interval[0], 4),
            ci_high=None if interval is None else round(interval[1], 4),
            detail=detail))
    if e3_head is not None:
        e3_total, e3_correct, e3_missing = _evaluate_pairs(
            answered, scut_features, e3_head)
        interval = _wilson_interval(e3_correct, e3_total)
        session.add(PreferenceEvaluationResult(
            run_id=run.id, experiment="E3", status="ready",
            pair_count=e3_total, correct_count=e3_correct, missing_count=e3_missing,
            accuracy=round(e3_correct / e3_total, 4) if e3_total else None,
            ci_low=None if interval is None else round(interval[0], 4),
            ci_high=None if interval is None else round(interval[1], 4),
            detail=_json({"feature_set": "scut-penultimate512-linear-head",
                          "training_pairs": len(train_pairs)})))
    else:
        blocked_reasons["E3"] = (
            _blocked_reason(train_pairs, scut_features, "SCUT penultimate512"))
    if e2_head is None:
        blocked_reasons["E2"] = _blocked_reason(
            train_pairs, embedding_features, "identification embedding512")
    else:
        total, correct, missing = _evaluate_pairs(answered, embedding_features, e2_head)
        interval = _wilson_interval(correct, total)
        session.add(PreferenceEvaluationResult(
            run_id=run.id, experiment="E2", status="ready", pair_count=total,
            correct_count=correct, missing_count=missing,
            accuracy=round(correct / total, 4) if total else None,
            ci_low=None if interval is None else round(interval[0], 4),
            ci_high=None if interval is None else round(interval[1], 4),
            detail=_json({"feature_set": "identification-embedding512-linear-head",
                          "training_pairs": len(_usable_training_pairs(
                              train_pairs, embedding_features))})))
    if e4_head is None:
        blocked_reasons["E4"] = _blocked_reason(
            train_pairs, e4_features, "identification-plus-SCUT")
    else:
        total, correct, missing = _evaluate_pairs(answered, e4_features, e4_head)
        interval = _wilson_interval(correct, total)
        session.add(PreferenceEvaluationResult(
            run_id=run.id, experiment="E4", status="ready", pair_count=total,
            correct_count=correct, missing_count=missing,
            accuracy=round(correct / total, 4) if total else None,
            ci_low=None if interval is None else round(interval[0], 4),
            ci_high=None if interval is None else round(interval[1], 4),
            detail=_json({"feature_set": "identification-plus-scut-linear-head",
                          "training_pairs": len(_usable_training_pairs(
                              train_pairs, e4_features))})))
    for experiment, reason in blocked_reasons.items():
        session.add(PreferenceEvaluationResult(
            run_id=run.id, experiment=experiment, status="blocked",
            pair_count=0, correct_count=0, missing_count=0,
            detail=_json({"reason": reason})))
    session.commit()
    return run


def run_detail(session: Session, run: PreferenceEvaluationRun) -> dict:
    results = session.execute(
        select(PreferenceEvaluationResult)
        .where(PreferenceEvaluationResult.run_id == run.id)
        .order_by(PreferenceEvaluationResult.experiment)).scalars().all()
    return {
        "id": run.id,
        "evaluation_version": run.evaluation_version,
        "model_version": run.model_version,
        "model_hash": run.model_hash,
        "pair_cutoff_id": run.pair_cutoff_id,
        "input_revision": run.input_revision,
        "status": run.status,
        "manifest": json.loads(run.manifest) if run.manifest else None,
        "created_at": run.created_at,
        "results": [{
            "experiment": result.experiment,
            "status": result.status,
            "pair_count": result.pair_count,
            "correct_count": result.correct_count,
            "missing_count": result.missing_count,
            "accuracy": result.accuracy,
            "ci_low": result.ci_low,
            "ci_high": result.ci_high,
            "detail": json.loads(result.detail) if result.detail else None,
        } for result in results],
    }
