"""发布及增量评分共用的输入契约。"""
from __future__ import annotations

import hashlib
import json
import math

import numpy as np
from sqlalchemy import select

from app.db.models import KVSetting


def active_publication(session) -> tuple[str | None, int | None]:
    rows = dict(session.execute(select(KVSetting.key, KVSetting.value).where(
        KVSetting.key.in_(("active_pers_model", "active_score_run_id")))).all())
    try:
        version = json.loads(rows.get("active_pers_model", "null"))
        run_id = json.loads(rows.get("active_score_run_id", "null"))
    except (ValueError, TypeError):
        return None, None
    return (version if isinstance(version, str) else None,
            run_id if type(run_id) is int else None)


def revision(identity, score, quality) -> str:
    embedding = identity.mean_embedding
    values = [identity.id, identity.video_id, identity.rep_face_id, identity.n_samples,
              hashlib.sha256(embedding).hexdigest() if embedding is not None else None,
              score.base_score if score else None,
              score.base_model_version if score else None, 0.0 if quality is None else quality]
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def feature(identity, score, quality, dimension: int) -> np.ndarray | None:
    embedding = identity.mean_embedding
    if embedding is None or len(embedding) != (dimension - 2) * 4:
        return None
    base_score = score.base_score if score else None
    values = np.concatenate([
        np.frombuffer(embedding, dtype=np.float32),
        np.asarray([0.5 if base_score is None else base_score / 100,
                    0.0 if quality is None else quality], dtype=np.float32)])
    return values if np.isfinite(values).all() else None


def predict(model: dict, values: np.ndarray) -> float:
    normalized = np.clip((values - model["x_mean"]) / model["x_std"], -10, 10)
    result = float(model["w"] @ normalized + model["b"])
    if not math.isfinite(result):
        raise ValueError("non-finite personal utility")
    return result


def current_score(identity, score, quality, version, run_id) -> bool:
    return bool(score is not None and version and run_id is not None
                and score.pers_model_version == version and score.pers_run_id == run_id
                and score.pers_input_revision == revision(identity, score, quality)
                and score.personalized_score is not None
                and math.isfinite(score.personalized_score))
