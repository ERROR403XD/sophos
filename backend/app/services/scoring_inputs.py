"""发布及增量评分共用的输入契约。"""
from __future__ import annotations

import hashlib
import json
import math

import numpy as np
from sqlalchemy import select

from app.db.models import KVSetting, ScoreRun


def active_publication(session) -> tuple[str | None, int | None]:
    rows = dict(session.execute(select(KVSetting.key, KVSetting.value).where(
        KVSetting.key.in_(("active_pers_model", "active_score_run_id")))).all())
    try:
        version = json.loads(rows.get("active_pers_model", "null"))
    except (ValueError, TypeError):
        version = None
    try:
        run_id = json.loads(rows.get("active_score_run_id", "null"))
    except (ValueError, TypeError):
        run_id = None
    return (version if isinstance(version, str) else None,
            run_id if type(run_id) is int else None)


def verified_publication(session) -> tuple[str | None, int | None]:
    """展示和增量计算须核实发布状态。发布并发校验仍比较原始指针。"""
    version, run_id = active_publication(session)
    if not version or run_id is None or not 0 < run_id < 2 ** 63:
        return version, None
    active = session.scalar(select(ScoreRun.id).where(
        ScoreRun.id == run_id, ScoreRun.model_version == version, ScoreRun.status == "active"))
    return version, active


def revision(identity, score, quality) -> str:
    embedding = identity.mean_embedding
    values = [identity.id, identity.video_id, identity.rep_face_id, identity.n_samples,
              hashlib.sha256(embedding).hexdigest() if embedding is not None else None,
              score.base_score if score else None,
              score.base_model_version if score else None, 0.0 if quality is None else quality]
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def valid_score(value, *, personal: bool = False) -> bool:
    if value is None:
        return False
    return 0.01 <= value <= 99.99 if personal else 0 <= value <= 100


def feature_values(embedding, base_score, quality, dimension: int) -> np.ndarray | None:
    if (embedding is None or len(embedding) != (dimension - 2) * 4
            or (base_score is not None and not valid_score(base_score))
            or (quality is not None and not 0 <= quality <= 1)):
        return None
    vector = np.frombuffer(embedding, dtype=np.float32)
    if not np.isfinite(vector).all() or not np.any(vector):
        return None
    return np.concatenate([vector, np.asarray([
        0.5 if base_score is None else base_score / 100,
        0.0 if quality is None else quality], dtype=np.float32)])


def feature(identity, score, quality, dimension: int) -> np.ndarray | None:
    return feature_values(identity.mean_embedding, score.base_score if score else None,
                          quality, dimension)


def validate_linear_model(model, dimension: int) -> None:
    for name in ("w", "x_mean", "x_std"):
        array = np.asarray(model[name])
        if (array.shape != (dimension,) or array.dtype.kind not in "fiu"
                or not np.isfinite(array).all()):
            raise ValueError(f"invalid model {name}")
    if np.any(np.asarray(model["x_std"]) <= 0):
        raise ValueError("model standard deviations must be positive")
    bias = np.asarray(model["b"])
    if bias.size != 1 or bias.dtype.kind not in "fiu" or not math.isfinite(float(bias.item())):
        raise ValueError("invalid model bias")


def standardized_features(model: dict, values: np.ndarray) -> np.ndarray:
    dimension = model["w"].shape
    if (values.shape[-1:] != dimension or model["x_mean"].shape != dimension
            or model["x_std"].shape != dimension or not np.isfinite(values).all()
            or not np.isfinite(model["x_std"]).all() or np.any(model["x_std"] <= 0)):
        raise ValueError("invalid personal prediction inputs")
    try:
        with np.errstate(over="raise", invalid="raise", divide="raise"):
            standardized = (values - model["x_mean"]) / model["x_std"]
            if not np.isfinite(standardized).all():
                raise ValueError("invalid standardized features")
            return np.clip(standardized, -10, 10)
    except FloatingPointError as exc:
        raise ValueError("invalid personal normalization") from exc


def utility(model: dict, values: np.ndarray) -> np.ndarray:
    """批量和逐个推理共用同一效用函数。旧模型保留线性输出。"""
    normalized = standardized_features(model, values)
    try:
        with np.errstate(over="raise", invalid="raise", divide="raise"):
            if "residual_limit" in model:
                limit = model["residual_limit"]
                correction = normalized[..., :512] @ model["w"][:512] + model["b"]
                result = normalized[..., 512] * model["base_scale"] + limit * np.tanh(correction / limit)
            else:
                result = normalized @ model["w"] + model["b"]
    except FloatingPointError as exc:
        raise ValueError("invalid personal prediction arithmetic") from exc
    if not np.isfinite(result).all():
        raise ValueError("non-finite personal utility")
    return result


def predict(model: dict, values: np.ndarray) -> float:
    if values.ndim != 1:
        raise ValueError("expected one feature vector")
    return float(utility(model, values))


def current_score(identity, score, quality, version, run_id) -> bool:
    from app.services.personalizer import FEATURE_DIM

    return bool(score is not None and version and run_id is not None
                and score.pers_model_version == version and score.pers_run_id == run_id
                and valid_score(score.personalized_score, personal=True)
                and feature(identity, score, quality, FEATURE_DIM) is not None
                and score.pers_input_revision == revision(identity, score, quality))
