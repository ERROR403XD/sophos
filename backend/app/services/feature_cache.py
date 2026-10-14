"""S4 frozen SCUT penultimate feature cache."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import cv2
import numpy as np
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import FaceIdentity, FeatureCacheRun, IdentityFeatureCache
from app.services.scorer import MODEL_VERSION, preprocess_bgr_crop

FEATURE_SCHEMA = "scut-penultimate512-v1"


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def model_hash() -> str:
    path = settings.final_models_dir() / "beauty_scut.onnx"
    if not path.is_file():
        raise FileNotFoundError(f"SCUT model missing: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _input_revision(session: Session) -> str:
    payload = {
        "identity_count": session.execute(
            select(func.count()).select_from(FaceIdentity)).scalar_one(),
        "identity_max": session.execute(
            select(func.max(FaceIdentity.id))).scalar_one() or 0,
        "rep_face_max": session.execute(
            select(func.max(FaceIdentity.rep_face_id))).scalar_one() or 0,
    }
    return "v1:" + hashlib.sha256(_json(payload).encode()).hexdigest()


def create_run(session: Session) -> FeatureCacheRun:
    revision = _input_revision(session)
    ready = session.execute(select(FeatureCacheRun).where(
        FeatureCacheRun.model_hash == model_hash(),
        FeatureCacheRun.input_revision == revision,
        FeatureCacheRun.status == "ready").order_by(
            FeatureCacheRun.id.desc())).scalars().first()
    if ready is not None:
        return ready
    building = session.execute(select(FeatureCacheRun).where(
        FeatureCacheRun.model_hash == model_hash(),
        FeatureCacheRun.input_revision == revision,
        FeatureCacheRun.status == "building").order_by(
            FeatureCacheRun.id.desc())).scalars().first()
    if building is not None:
        return building
    expected = session.execute(
        select(func.count()).select_from(FaceIdentity)).scalar_one()
    run = FeatureCacheRun(
        model_version=MODEL_VERSION, model_hash=model_hash(),
        feature_schema=FEATURE_SCHEMA, input_revision=revision,
        expected_identities=expected, status="building")
    session.add(run)
    session.commit()
    session.refresh(run)
    return run


class PenultimateScorer:
    """SCUT model with the 512-d flatten output exposed."""

    version = MODEL_VERSION

    def __init__(self, model_path: str | Path, providers=None):
        import onnxruntime as ort

        from app.services.face_engine import ort_session_options

        self.session = ort.InferenceSession(
            str(model_path), providers=providers,
            sess_options=ort_session_options())
        self.input_name = self.session.get_inputs()[0].name

    def feature(self, image_bgr: np.ndarray) -> np.ndarray:
        height, width = image_bgr.shape[:2]
        output = np.asarray(self.session.run(None, {
            self.input_name: preprocess_bgr_crop(
                image_bgr, (0.0, 0.0, float(width), float(height)))
        })[0]).reshape(-1)
        if output.shape != (512,) or not np.isfinite(output).all():
            raise ValueError("invalid SCUT penultimate feature")
        return output.astype(np.float32, copy=False)


def _load_image(identity_id: int) -> np.ndarray:
    from app.services import thumbs

    path = thumbs.find_thumb(identity_id)
    if path is None:
        raise FileNotFoundError(f"representative thumbnail missing: identity {identity_id}")
    image = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"representative thumbnail unreadable: identity {identity_id}")
    return image


def execute_run(session: Session, run: FeatureCacheRun, scorer: PenultimateScorer,
                progress=None) -> dict:
    run_id = run.id
    try:
        if run.status == "ready":
            return json.loads(run.result_summary or "{}")
        identities = session.execute(
            select(FaceIdentity.id).order_by(FaceIdentity.id)).scalars().all()
        run.expected_identities = len(identities)
        session.commit()
        cached = set(session.execute(select(IdentityFeatureCache.identity_id).where(
            IdentityFeatureCache.run_id == run.id)).scalars())
        for index, identity_id in enumerate(identities, start=1):
            if identity_id not in cached:
                session.add(IdentityFeatureCache(
                    run_id=run.id, identity_id=identity_id,
                    feature=scorer.feature(_load_image(identity_id)).tobytes()))
                session.commit()
            run.cached_identities = index
            if progress is not None:
                progress(index, len(identities))
        coverage = session.execute(select(func.count()).select_from(
            IdentityFeatureCache).where(
                IdentityFeatureCache.run_id == run.id)).scalar_one()
        if coverage != len(identities):
            raise ValueError("feature cache coverage mismatch")
        summary = {"identities": coverage, "feature_schema": FEATURE_SCHEMA,
                   "feature_dim": 512}
        run.result_summary = _json(summary)
        run.error = None
        run.status = "ready"
        session.commit()
        return summary
    except Exception as exc:
        session.rollback()
        run = session.get(FeatureCacheRun, run_id)
        if run is not None:
            run.status = "failed"
            run.error = f"{type(exc).__name__}: {exc}"
            session.commit()
        raise


def latest_ready_features(session: Session) -> dict[int, np.ndarray]:
    run = session.execute(select(FeatureCacheRun).where(
        FeatureCacheRun.status == "ready").order_by(
        FeatureCacheRun.id.desc())).scalars().first()
    if run is None:
        return {}
    return {
        identity_id: np.frombuffer(feature, dtype=np.float32)
        for identity_id, feature in session.execute(
            select(IdentityFeatureCache.identity_id, IdentityFeatureCache.feature)
            .where(IdentityFeatureCache.run_id == run.id)).all()
    }
