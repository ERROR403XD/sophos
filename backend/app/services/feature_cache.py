"""按评分观察、实际模型和预处理契约增量缓存 SCUT 特征。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import FeatureCacheRun, IdentityFeatureCache, ScoringCrop
from app.services import scoring_crops
from app.services.scorer import MODEL_VERSION, PREPROCESS_VERSION, preprocess_scoring_crop

FEATURE_SCHEMA = "scut-penultimate512-scoring-crop-v2"


def _json(value: object) -> str:
    return scoring_crops.serialize(value)


def model_hash(path: Path | None = None) -> str:
    path = path or settings.final_models_dir() / "beauty_scut_penultimate512.onnx"
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _input_revision(session: Session) -> str:
    return scoring_crops.digest(scoring_crops.manifest(session))


def _contract(run: FeatureCacheRun, expected_model_hash: str) -> bool:
    return (run.model_hash == expected_model_hash and run.feature_schema == FEATURE_SCHEMA
            and run.preprocess_version == PREPROCESS_VERSION and run.input_manifest is not None)


def _feature(row: IdentityFeatureCache) -> np.ndarray:
    if hashlib.sha256(row.feature).hexdigest() != row.feature_hash:
        raise ValueError("cached feature hash mismatch")
    values = np.frombuffer(row.feature, dtype=np.float32)
    if values.shape != (512,) or not np.isfinite(values).all():
        raise ValueError("invalid cached feature")
    return values


def _run_entries(run: FeatureCacheRun) -> dict[int, dict]:
    manifest = json.loads(run.input_manifest)
    if scoring_crops.digest(manifest) != run.input_revision:
        raise ValueError("feature input manifest hash mismatch")
    return {entry["identity_id"]: entry for entry in manifest}


def _verify_rows(session: Session, run: FeatureCacheRun, manifest: list[dict]) -> None:
    expected = {entry["identity_id"]: entry for entry in manifest if "missing" not in entry}
    rows = session.execute(select(IdentityFeatureCache).where(
        IdentityFeatureCache.run_id == run.id)).scalars().all()
    if {row.identity_id for row in rows} != set(expected):
        raise ValueError("feature cache coverage mismatch")
    for row in rows:
        entry = expected[row.identity_id]
        if row.input_revision != scoring_crops.digest(entry) or row.crop_id != entry["crop_id"]:
            raise ValueError("cached input mismatch")
        _feature(row)


def _verify_inputs(session: Session, manifest: list[dict]) -> None:
    identifiers = [entry["identity_id"] for entry in manifest]
    current = scoring_crops.manifest(session, identifiers)
    if current != manifest:
        raise ValueError("scoring crop inputs changed")
    for entry in manifest:
        if "missing" not in entry:
            crop = session.get(ScoringCrop, entry["crop_id"])
            if crop is None:
                raise ValueError("scoring crop record missing")
            scoring_crops.load(crop)


def create_run(session: Session) -> FeatureCacheRun:
    manifest = scoring_crops.manifest(session)
    revision = scoring_crops.digest(manifest)
    current_model = model_hash()
    candidates = session.execute(select(FeatureCacheRun).where(
        FeatureCacheRun.model_hash == current_model,
        FeatureCacheRun.feature_schema == FEATURE_SCHEMA,
        FeatureCacheRun.preprocess_version == PREPROCESS_VERSION,
        FeatureCacheRun.input_revision == revision,
        FeatureCacheRun.status.in_(("ready", "partial", "building")))
        .order_by(FeatureCacheRun.id.desc())).scalars()
    for candidate in candidates:
        if candidate.input_manifest != _json(manifest):
            continue
        if candidate.status != "building":
            _verify_inputs(session, manifest)
            try:
                _verify_rows(session, candidate, manifest)
            except ValueError:
                continue
        return candidate
    run = FeatureCacheRun(
        model_version=MODEL_VERSION, model_hash=current_model,
        feature_schema=FEATURE_SCHEMA, preprocess_version=PREPROCESS_VERSION,
        input_revision=revision, input_manifest=_json(manifest),
        expected_identities=len(manifest), status="building")
    session.add(run)
    session.commit()
    session.refresh(run)
    return run


class PenultimateScorer:
    """SCUT 512 维输出，输入与基础评分使用同一无损 crop。"""

    version = MODEL_VERSION

    def __init__(self, model_path: str | Path, providers=None):
        import onnxruntime as ort

        from app.services.face_engine import ort_session_options

        self.model_hash = model_hash(Path(model_path))
        self.session = ort.InferenceSession(str(model_path), providers=providers,
                                           sess_options=ort_session_options())
        if model_hash(Path(model_path)) != self.model_hash:
            raise ValueError("feature model changed during load")
        self.input_name = self.session.get_inputs()[0].name

    def feature(self, image_bgr: np.ndarray) -> np.ndarray:
        output = np.asarray(self.session.run(None, {
            self.input_name: preprocess_scoring_crop(image_bgr)})[0]).reshape(-1)
        if output.shape != (512,) or not np.isfinite(output).all():
            raise ValueError("invalid SCUT penultimate feature")
        return output.astype(np.float32, copy=False)


def execute_run(session: Session, run: FeatureCacheRun, scorer: PenultimateScorer,
                progress=None) -> dict:
    run_id = run.id
    try:
        if not _contract(run, model_hash()) or scorer.model_hash != run.model_hash:
            raise ValueError("feature model or preprocessing contract changed")
        manifest = json.loads(run.input_manifest)
        if scoring_crops.digest(manifest) != run.input_revision:
            raise ValueError("feature input manifest hash mismatch")
        _verify_inputs(session, manifest)
        if run.status in ("ready", "partial"):
            _verify_rows(session, run, manifest)
            return json.loads(run.result_summary or "{}")
        candidates = session.execute(select(IdentityFeatureCache, FeatureCacheRun)
            .join(FeatureCacheRun, FeatureCacheRun.id == IdentityFeatureCache.run_id)
            .where(FeatureCacheRun.model_hash == run.model_hash,
                   FeatureCacheRun.feature_schema == FEATURE_SCHEMA,
                   FeatureCacheRun.preprocess_version == PREPROCESS_VERSION,
                   FeatureCacheRun.status.in_(("ready", "partial")))
            .order_by(IdentityFeatureCache.id.desc())).all()
        reusable = {}
        previous_manifests = {}
        for row, previous_run in candidates:
            if _contract(previous_run, run.model_hash):
                try:
                    if previous_run.id not in previous_manifests:
                        previous_manifests[previous_run.id] = _run_entries(previous_run)
                    entry = previous_manifests[previous_run.id][row.identity_id]
                    if row.input_revision == scoring_crops.digest(entry):
                        reusable.setdefault((row.identity_id, row.input_revision), row)
                except (ValueError, TypeError, KeyError):
                    continue
        existing = {row.identity_id: row for row in session.execute(select(IdentityFeatureCache)
                    .where(IdentityFeatureCache.run_id == run.id)).scalars()}
        reused = inferred = 0
        missing = []
        for index, entry in enumerate(manifest, start=1):
            identity_id = entry["identity_id"]
            if "missing" in entry:
                missing.append(entry)
            else:
                revision = scoring_crops.digest(entry)
                row = existing.get(identity_id)
                prior = row or reusable.get((identity_id, revision))
                values = None
                if prior is not None and prior.input_revision == revision and prior.crop_id == entry["crop_id"]:
                    try:
                        values = _feature(prior)
                    except ValueError:
                        pass
                if values is None:
                    crop = session.get(ScoringCrop, entry["crop_id"])
                    values = np.asarray(scorer.feature(scoring_crops.load(crop)), dtype=np.float32)
                    if values.shape != (512,) or not np.isfinite(values).all():
                        raise ValueError("invalid SCUT penultimate feature")
                    inferred += 1
                else:
                    reused += 1
                if row is None:
                    row = IdentityFeatureCache(run_id=run.id, identity_id=identity_id)
                    session.add(row)
                row.feature = values.tobytes()
                row.feature_hash = hashlib.sha256(row.feature).hexdigest()
                row.input_revision = revision
                row.crop_id = entry["crop_id"]
                run.cached_identities = inferred + reused
                session.commit()
            if progress is not None:
                progress(index, len(manifest))
        session.expire_all()
        if not _contract(run, model_hash()):
            raise ValueError("feature model or preprocessing contract changed")
        _verify_inputs(session, manifest)
        _verify_rows(session, run, manifest)
        summary = {"identities": inferred + reused, "expected_identities": len(manifest),
                   "inferred": inferred, "reused": reused, "missing": missing,
                   "feature_schema": FEATURE_SCHEMA, "feature_dim": 512}
        run.result_summary = _json(summary)
        run.error = None
        run.status = "partial" if missing else "ready"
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


def latest_ready_features(session: Session, identity_ids=None, *, evidence: dict | None = None) -> dict[int, np.ndarray]:
    try:
        current_model = model_hash()
    except FileNotFoundError:
        return {}
    if evidence is not None:
        evidence.update(model_hash=current_model, feature_schema=FEATURE_SCHEMA,
                        preprocess_version=PREPROCESS_VERSION, identities={})
    manifests = {entry["identity_id"]: entry for entry in scoring_crops.manifest(session, identity_ids)
                 if "missing" not in entry}
    query = (select(IdentityFeatureCache, FeatureCacheRun)
             .join(FeatureCacheRun, FeatureCacheRun.id == IdentityFeatureCache.run_id)
             .where(FeatureCacheRun.status.in_(("ready", "partial")),
                    FeatureCacheRun.model_hash == current_model,
                    FeatureCacheRun.feature_schema == FEATURE_SCHEMA,
                    FeatureCacheRun.preprocess_version == PREPROCESS_VERSION,
                    IdentityFeatureCache.identity_id.in_(manifests))
             .order_by(IdentityFeatureCache.id.desc()))
    result = {}
    checked = {}
    run_manifests = {}
    for row, run in session.execute(query):
        if row.identity_id in result or not _contract(run, current_model):
            continue
        entry = manifests[row.identity_id]
        if row.input_revision != scoring_crops.digest(entry) or row.crop_id != entry["crop_id"]:
            continue
        try:
            if run.id not in run_manifests:
                run_manifests[run.id] = _run_entries(run)
            if run_manifests[run.id].get(row.identity_id) != entry:
                continue
            if row.crop_id not in checked:
                crop = session.get(ScoringCrop, row.crop_id)
                scoring_crops.load(crop)
                checked[row.crop_id] = True
            result[row.identity_id] = _feature(row)
            if evidence is not None:
                evidence["identities"][str(row.identity_id)] = {
                    "run_id": run.id, "crop_id": row.crop_id, "input_revision": row.input_revision,
                    "feature_hash": row.feature_hash}
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return result
