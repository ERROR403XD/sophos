"""S3：shadow generation 的多帧基础评分缓存。"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import cv2
import numpy as np
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (ExtractionRun, ShadowIdentity, ShadowIdentityScore,
                           ShadowObservation, ShadowObservationScore, ShadowScoreRun)
from app.services.scorer import BaseScorer, MODEL_VERSION

FEATURE_SCHEMA = "scut_raw_bbox_v1"
AGGREGATION_VERSION = "median_v1"


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _model_hash() -> str:
    path = settings.final_models_dir() / "beauty_scut.onnx"
    if not path.is_file():
        raise FileNotFoundError(f"SCUT model missing: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _input_revision(session: Session, run: ExtractionRun) -> str:
    observations = session.execute(select(
        ShadowObservation.id, ShadowObservation.crop_hash, ShadowObservation.source_asset_hash,
        ShadowObservation.source_frame_width, ShadowObservation.source_frame_height,
        ShadowObservation.asset_x1, ShadowObservation.asset_y1,
        ShadowObservation.asset_x2, ShadowObservation.asset_y2,
        ShadowObservation.created_at)
        .where(ShadowObservation.run_id == run.id).order_by(ShadowObservation.id)).all()
    payload = [[row[0], row[1], row[2], row[3]] for row in observations]
    return hashlib.sha256(_json({
        "extraction_run_id": run.id,
        "extraction_config_hash": run.config_hash,
        "observations": payload,
    }).encode()).hexdigest()


def _existing_ready(session: Session, extraction_run_id: int, model_hash: str,
                    input_revision: str) -> ShadowScoreRun | None:
    return session.execute(select(ShadowScoreRun).where(
        ShadowScoreRun.extraction_run_id == extraction_run_id,
        ShadowScoreRun.model_hash == model_hash,
        ShadowScoreRun.input_revision == input_revision,
        ShadowScoreRun.status == "ready").order_by(
            ShadowScoreRun.id.desc())).scalars().first()


def create_run(session: Session, extraction_run: ExtractionRun) -> ShadowScoreRun:
    if extraction_run.status != "ready":
        raise ValueError("shadow extraction run is not ready")
    model_hash = _model_hash()
    input_revision = _input_revision(session, extraction_run)
    ready = _existing_ready(session, extraction_run.id, model_hash, input_revision)
    if ready is not None:
        return ready
    model_runs = select(ShadowScoreRun.id).where(
        ShadowScoreRun.extraction_run_id == extraction_run.id,
        ShadowScoreRun.model_hash == model_hash,
        ShadowScoreRun.status != "ready").scalar_subquery()
    session.execute(delete(ShadowIdentityScore).where(
        ShadowIdentityScore.run_id.is_(model_runs)))
    session.execute(delete(ShadowObservationScore).where(
        ShadowObservationScore.run_id.is_(model_runs)))
    session.execute(delete(ShadowScoreRun).where(
        ShadowScoreRun.id.is_(model_runs)))
    manifest = {
        "extraction_run_id": extraction_run.id,
        "extraction_config_hash": extraction_run.config_hash,
        "model_version": MODEL_VERSION,
        "model_hash": model_hash,
        "feature_schema": FEATURE_SCHEMA,
        "aggregation_version": AGGREGATION_VERSION,
    }
    run = ShadowScoreRun(
        extraction_run_id=extraction_run.id, model_version=MODEL_VERSION,
        model_hash=model_hash, input_revision=input_revision,
        feature_schema=FEATURE_SCHEMA,
        aggregation_version=AGGREGATION_VERSION, manifest=_json(manifest))
    session.add(run)
    session.flush()
    return run


def _score_observation(scorer: BaseScorer, observation: ShadowObservation) -> tuple[float, float]:
    if not observation.source_asset_hash or not observation.thumb_path:
        raise ValueError(f"observation {observation.id} has no protected source asset")
    path = Path(settings.data_dir) / "thumbs" / observation.thumb_path
    data = np.fromfile(path, dtype=np.uint8)
    image = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"observation asset unreadable: {path}")
    height, width = image.shape[:2]
    source_width = observation.source_frame_width
    source_height = observation.source_frame_height
    if not source_width or not source_height:
        raise ValueError(f"observation {observation.id} has no source frame geometry")
    if width <= 0 or height <= 0 or source_width <= 0 or source_height <= 0:
        raise ValueError(f"observation {observation.id} has invalid frame geometry")
    asset_bbox = (observation.asset_x1, observation.asset_y1,
                  observation.asset_x2, observation.asset_y2)
    if any(value is None for value in asset_bbox):
        raise ValueError(f"observation {observation.id} has no source asset bbox")
    scale_x = source_width / width
    scale_y = source_height / height
    bbox = (asset_bbox[0] * scale_x, asset_bbox[1] * scale_y,
            asset_bbox[2] * scale_x, asset_bbox[3] * scale_y)
    raw = scorer.score_raw(image, bbox)
    if not math.isfinite(raw):
        raise ValueError(f"non-finite score for observation {observation.id}")
    return raw, (min(5.0, max(1.0, raw)) - 1.0) / 4.0 * 100.0


def execute_run(session: Session, run: ShadowScoreRun, scorer: BaseScorer,
                 progress=None) -> dict:
    run_id = run.id
    if run.status == "ready" and run.result_summary:
        return json.loads(run.result_summary)
    extraction = session.get(ExtractionRun, run.extraction_run_id)
    observations = session.execute(select(ShadowObservation).where(
        ShadowObservation.run_id == extraction.id).order_by(
            ShadowObservation.id)).scalars().all()
    identities = session.execute(select(ShadowIdentity).where(
        ShadowIdentity.run_id == extraction.id).order_by(
            ShadowIdentity.id)).scalars().all()
    try:
        cache = {(row.observation_id, row.crop_hash): row
                 for row in session.execute(select(ShadowObservationScore).where(
                     ShadowObservationScore.run_id == run.id)).scalars()}
        for index, observation in enumerate(observations, start=1):
            key = (observation.id, observation.source_asset_hash)
            if key in cache:
                continue
            raw, score = _score_observation(scorer, observation)
            session.add(ShadowObservationScore(
                run_id=run.id, observation_id=observation.id,
                raw_score=raw, score=score,
                crop_hash=observation.source_asset_hash or ""))
            if progress is not None:
                progress(index, len(observations))
            session.commit()
        observation_scores = session.execute(select(ShadowObservationScore).where(
            ShadowObservationScore.run_id == run.id).order_by(
                ShadowObservationScore.observation_id)).scalars().all()
        if any(not math.isfinite(row.raw_score) or not 0 <= row.score <= 100
               for row in observation_scores):
            raise ValueError("invalid cached observation score")
        score_by_observation = {row.observation_id: row for row in observation_scores}
        if set(score_by_observation) != {observation.id for observation in observations}:
            raise ValueError("observation score coverage mismatch")
        for identity in identities:
            try:
                member_ids = (json.loads(identity.member_observation_ids)
                              if identity.member_observation_ids
                              else [identity.rep_observation_id])
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"shadow identity {identity.id} has invalid member list") from exc
            rows = [score_by_observation[observation_id]
                    for observation_id in member_ids
                    if observation_id in score_by_observation]
            if len(rows) != len(member_ids):
                raise ValueError(f"shadow identity {identity.id} has missing members")
            values = [row.score for row in rows]
            if not values:
                raise ValueError(f"shadow identity {identity.id} has no score")
            raw_values = [row.raw_score for row in rows]
            raw = float(np.median(raw_values))
            score = float(np.median(values))
            if not math.isfinite(raw) or not math.isfinite(score):
                raise ValueError("non-finite shadow median")
            detail = [{"observation_id": row.observation_id,
                       "raw_score": row.raw_score,
                       "score": row.score}
                      for row in rows]
            session.add(ShadowIdentityScore(
                run_id=run.id, identity_id=identity.id, raw_score=raw,
                score=float(round(score, 1)), observation_count=len(values),
                score_spread=float(round(max(values) - min(values), 1)),
                detail_json=_json(detail)))
        run.result_summary = _json({
            "observations": len(observations), "identities": len(identities),
            "feature_schema": FEATURE_SCHEMA,
            "aggregation_version": AGGREGATION_VERSION})
        run.error = None
        run.status = "ready"
        session.commit()
        return json.loads(run.result_summary)
    except Exception as exc:
        session.rollback()
        result = session.execute(update(ShadowScoreRun).where(
            ShadowScoreRun.id == run_id).values(
            status="failed", error=f"{type(exc).__name__}: {exc}"))
        changed = result.rowcount
        if changed:
            session.commit()
        else:
            session.rollback()
        raise
