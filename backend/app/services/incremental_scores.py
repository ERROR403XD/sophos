"""以不可变发布分布为参考，幂等补齐当前对象评分。"""
from __future__ import annotations

import hashlib
import json
from collections import OrderedDict
from pathlib import Path
from threading import Lock

import numpy as np
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db.models import (Face, FaceIdentity, FaceScore, IdentityScoreRun,
                           IncrementalIdentityScore, KVSetting, ScoreRun)
from app.services import personalizer, scoring_inputs

CURSOR_KEY = "incremental_score_cursor"
_references: OrderedDict = OrderedDict()
_reference_lock = Lock()


def _inputs(session: Session, identity_ids: list[int]) -> dict:
    if not identity_ids:
        return {}
    rows = session.execute(select(FaceIdentity, FaceScore, Face.quality_score)
        .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id)
        .outerjoin(Face, Face.id == FaceIdentity.rep_face_id)
        .where(FaceIdentity.id.in_(identity_ids))).all()
    return {identity.id: (identity, score, quality) for identity, score, quality in rows}


def _reference(session: Session, run: ScoreRun) -> tuple[np.ndarray, np.ndarray]:
    key = (str(session.bind.url), run.id, run.model_hash, run.input_revision, run.result_summary)
    with _reference_lock:
        if key in _references:
            return _references[key]
    rows = session.execute(select(IdentityScoreRun.raw_score, IdentityScoreRun.score)
        .where(IdentityScoreRun.run_id == run.id)
        .order_by(IdentityScoreRun.raw_score)).all()
    if not rows or len(rows) != run.expected_identities:
        raise ValueError("missing publication reference")
    values = np.asarray(rows, dtype=np.float64)
    if not np.isfinite(values).all():
        raise ValueError("invalid publication reference")
    raw, first = np.unique(values[:, 0], return_index=True)
    scores = values[first, 1]
    if np.any(np.diff(scores) < 0) or np.any(scores < 0.01) or np.any(scores > 99.99):
        raise ValueError("invalid publication calibration")
    raw.setflags(write=False)
    scores.setflags(write=False)
    with _reference_lock:
        _references[key] = (raw, scores)
        while len(_references) > 4:
            _references.popitem(last=False)
    return raw, scores


def calibrated_score(raw: float, reference: tuple[np.ndarray, np.ndarray]) -> float:
    if not np.isfinite(raw):
        raise ValueError("non-finite personal utility")
    values, percentiles = reference
    score = float(np.interp(raw, values, percentiles, left=0.01, right=99.99))
    if not scoring_inputs.valid_score(score, personal=True):
        raise ValueError("invalid calibrated score")
    return round(score, 4)


def score_identities(session: Session, models_dir: Path, identity_ids: list[int], *,
                     before_publish=None) -> dict:
    if session.new or session.dirty or session.deleted:
        raise ValueError("incremental scoring requires a committed input boundary")
    version, run_id = scoring_inputs.verified_publication(session)
    result = {"run_id": run_id, "ready": 0, "missing": 0, "failed": 0,
              "unchanged": 0, "stale": 0}
    run = session.get(ScoreRun, run_id) if run_id is not None else None
    if (not version or run is None or run.status != "active"
            or run.model_version != version or not run.model_hash):
        result["reason"] = "no_valid_active_publication"
        return result
    model_hash = run.model_hash
    inputs = _inputs(session, identity_ids)
    pending = {}
    for identity_id, (identity, score, quality) in inputs.items():
        if scoring_inputs.current_score(identity, score, quality, version, run_id):
            result["unchanged"] += 1
            continue
        input_revision = scoring_inputs.revision(identity, score, quality)
        existing = session.get(IncrementalIdentityScore, (run_id, identity_id, input_revision))
        if existing is not None and existing.status == "missing":
            result["missing"] += 1
            continue
        pending[identity_id] = {"revision": input_revision, "status": "failed",
                                "raw": None, "score": None, "error": None}
    if not pending:
        return result
    try:
        model = personalizer._load(models_dir, version)
        if model["model_hash"] != model_hash:
            raise ValueError("active model hash changed")
        reference = _reference(session, run)
        for identity_id, item in pending.items():
            identity, score, quality = inputs[identity_id]
            values = scoring_inputs.feature(identity, score, quality, len(model["w"]))
            if values is None:
                item.update(status="missing", error="invalid_or_missing_features")
                continue
            try:
                raw = scoring_inputs.predict(model, values)
                item.update(status="ready", raw=raw, score=calibrated_score(raw, reference))
            except Exception as exc:
                item["error"] = type(exc).__name__
    except Exception as exc:
        for item in pending.values():
            item["error"] = type(exc).__name__
    session.rollback()
    if before_publish is not None:
        before_publish()
    try:
        session.execute(update(KVSetting).where(KVSetting.key == "active_score_run_id")
            .values(value=KVSetting.value, updated_at=KVSetting.updated_at))
        session.expire_all()
        if scoring_inputs.verified_publication(session) != (version, run_id):
            session.rollback()
            result["stale"] = len(pending)
            return result
        ready = any(item["status"] == "ready" for item in pending.values())
        try:
            matches = not ready or hashlib.sha256(
                (Path(models_dir) / "personalizer" / f"{version}.npz").read_bytes()).hexdigest() == model_hash
        except OSError:
            matches = False
        if not matches:
            for item in pending.values():
                item.update(status="failed", raw=None, score=None, error="model_changed_before_publish")
        current = _inputs(session, list(pending))
        affected_videos = set()
        for identity_id, item in pending.items():
            values = current.get(identity_id)
            if values is None or scoring_inputs.revision(*values) != item["revision"]:
                result["stale"] += 1
                continue
            identity, score, quality = values
            record = session.get(IncrementalIdentityScore, (run_id, identity_id, item["revision"]))
            if record is None:
                record = IncrementalIdentityScore(run_id=run_id, identity_id=identity_id,
                    input_revision=item["revision"], model_hash=model_hash, attempts=0)
                session.add(record)
            if (record.status != "ready" or record.model_hash != model_hash
                    or record.raw_score is None or not np.isfinite(record.raw_score)
                    or not scoring_inputs.valid_score(record.score, personal=True)):
                record.model_hash = model_hash
                record.status = item["status"]
                record.raw_score = item["raw"]
                record.score = item["score"]
                record.error = item["error"]
                record.attempts += 1
            if record.status == "ready":
                if score is None:
                    score = FaceScore(identity_id=identity_id)
                    session.add(score)
                score.personalized_score = record.score
                score.pers_model_version = version
                score.pers_run_id = run_id
                score.pers_input_revision = item["revision"]
            result[record.status] += 1
            affected_videos.add(identity.video_id)
        session.flush()
        from app.services import aggregator
        for video_id in sorted(affected_videos):
            aggregator.recompute_video(session, video_id, commit=False)
        session.commit()
        return result
    except Exception:
        session.rollback()
        raise


def score_video(session: Session, models_dir: Path, video_id: int) -> dict:
    identity_ids = list(session.execute(select(FaceIdentity.id)
        .where(FaceIdentity.video_id == video_id)).scalars())
    return score_identities(session, models_dir, identity_ids)


def reconcile_batch(session: Session, models_dir: Path, *, limit: int = 500) -> dict:
    version, run_id = scoring_inputs.verified_publication(session)
    if version is None or run_id is None:
        return {"scanned": 0}
    cursor = session.get(KVSetting, CURSOR_KEY)
    try:
        state = json.loads(cursor.value) if cursor else {}
    except ValueError:
        state = {}
    after = state.get("after", 0) if state.get("run_id") == run_id else 0
    identity_ids = list(session.execute(select(FaceIdentity.id)
        .where(FaceIdentity.id > after).order_by(FaceIdentity.id)
        .limit(max(1, min(limit, 2000)))).scalars())
    result = score_identities(session, models_dir, identity_ids)
    session.rollback()
    session.execute(update(KVSetting).where(KVSetting.key == "active_score_run_id")
        .values(value=KVSetting.value, updated_at=KVSetting.updated_at))
    if scoring_inputs.verified_publication(session) == (version, run_id):
        cursor = session.get(KVSetting, CURSOR_KEY)
        value = json.dumps({"run_id": run_id, "after": identity_ids[-1] if identity_ids else 0})
        if cursor is None:
            session.add(KVSetting(key=CURSOR_KEY, value=value))
        else:
            cursor.value = value
    session.commit()
    return {**result, "scanned": len(identity_ids)}
