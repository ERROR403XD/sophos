import json
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import select, update

from app.db.models import (ExtractionRun, ShadowIdentity, ShadowIdentityScore,
                           ShadowObservation, ShadowObservationScore,
                           ShadowScoreRun)
from app.services import shadow_extraction, shadow_scores
from test_shadow_extraction import _sample, _video


def _ready_extraction(db, number):
    video = _video(db, number)
    extraction = ExtractionRun(
        source_revision_id=1, legacy_video_id=video.id, config_hash="extraction",
        config_json="{}", model_manifest="{}", status="ready")
    db.add(extraction)
    db.flush()
    first = shadow_extraction._persist_observation(
        db, extraction, _sample(0, np.linspace(0, 1, 8, dtype=np.float32)), None)
    second = shadow_extraction._persist_observation(
        db, extraction, _sample(1, np.linspace(0, 1, 8, dtype=np.float32)), None)
    identity = ShadowIdentity(
        run_id=extraction.id, n_samples=2, rep_observation_id=first.id,
        member_observation_ids=json.dumps([first.id, second.id]),
        quality_status="eligible")
    db.add(identity)
    db.flush()
    return extraction, (first, second)


def test_score_observation_maps_recorded_asset_bbox(db, tmp_path, monkeypatch):
    import cv2

    from app.config import settings

    video = _video(db, 44)
    extraction = ExtractionRun(
        source_revision_id=1, legacy_video_id=video.id, config_hash="extraction",
        config_json="{}", model_manifest="{}", status="ready")
    db.add(extraction)
    db.flush()
    observation = shadow_extraction._persist_observation(
        db, extraction, _sample(0, np.linspace(0, 1, 8, dtype=np.float32)), tmp_path)
    observation.thumb_path = f"shadow/{extraction.id}/{observation.id}.jpg"
    observation.source_asset_hash = "asset-hash"
    observation.source_frame_width, observation.source_frame_height = 640, 480
    observation.asset_x1, observation.asset_y1 = 10.0, 20.0
    observation.asset_x2, observation.asset_y2 = 50.0, 120.0
    db.commit()
    asset = Path(settings.data_dir) / "thumbs" / observation.thumb_path
    asset.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(asset), np.zeros((320, 160, 3), dtype=np.uint8))
    seen = {}

    class Scorer:
        def score_raw(self, image, bbox):
            seen["bbox"] = bbox
            return 3.0

    raw, score = shadow_scores._score_observation(Scorer(), observation)
    assert raw == 3.0 and score == 50.0
    assert seen["bbox"] == (40.0, 30.0, 200.0, 180.0)


def test_score_run_reuses_ready_cache_and_records_spread(db, monkeypatch):
    extraction, (first, second) = _ready_extraction(db, 40)
    monkeypatch.setattr(shadow_scores, "_model_hash", lambda: "model-hash")
    calls = []

    def fake_score(_scorer, observation):
        calls.append(observation.id)
        return (5.0, 100.0) if observation.id == first.id else (3.0, 50.0)

    monkeypatch.setattr(shadow_scores, "_score_observation", fake_score)
    score_run = shadow_scores.create_run(db, extraction)
    result = shadow_scores.execute_run(db, score_run, object())
    assert result["observations"] == 2 and result["identities"] == 1
    assert score_run.status == "ready"
    assert calls == [first.id, second.id]
    assert len(db.execute(select(ShadowObservationScore)).scalars().all()) == 2
    identity_score = db.execute(select(ShadowIdentityScore)).scalar_one()
    assert identity_score.observation_count == 2
    assert identity_score.raw_score == 4.0
    assert identity_score.score == 75.0
    assert identity_score.score_spread == 50.0

    reused = shadow_scores.create_run(db, extraction)
    assert reused.id == score_run.id
    monkeypatch.setattr(
        shadow_scores, "_score_observation",
        lambda *_: pytest.fail("ready cache must not decode"))
    assert shadow_scores.execute_run(db, reused, object()) == result


def test_failed_execute_preserves_original_exception_and_marks_run(db, monkeypatch):
    extraction, _ = _ready_extraction(db, 41)
    monkeypatch.setattr(shadow_scores, "_model_hash", lambda: "model-hash")

    def fail_score(*_):
        raise RuntimeError("score failed")

    monkeypatch.setattr(shadow_scores, "_score_observation", fail_score)
    run = shadow_scores.create_run(db, extraction)
    db.commit()
    with pytest.raises(RuntimeError, match="score failed"):
        shadow_scores.execute_run(db, run, object())
    db.expire_all()
    failed = db.get(ShadowScoreRun, run.id)
    assert failed.status == "failed"
    assert failed.error == "RuntimeError: score failed"




def test_create_run_replaces_only_non_ready_model_runs(db, monkeypatch):
    extraction, _ = _ready_extraction(db, 43)
    monkeypatch.setattr(shadow_scores, "_model_hash", lambda: "model-hash")
    stale = ShadowScoreRun(
        extraction_run_id=extraction.id, model_version="old",
        model_hash="model-hash", input_revision="old",
        feature_schema=shadow_scores.FEATURE_SCHEMA,
        aggregation_version=shadow_scores.AGGREGATION_VERSION,
        manifest="{}", status="failed")
    ready = ShadowScoreRun(
        extraction_run_id=extraction.id, model_version="ready",
        model_hash="model-hash", input_revision="ready",
        feature_schema=shadow_scores.FEATURE_SCHEMA,
        aggregation_version=shadow_scores.AGGREGATION_VERSION,
        manifest="{}", status="ready")
    db.add_all([stale, ready])
    db.commit()
    stale_id, ready_id = stale.id, ready.id

    rebuilt = shadow_scores.create_run(db, extraction)
    db.commit()
    db.expire_all()
    assert rebuilt.id != ready_id
    assert db.get(ShadowScoreRun, stale_id) is None
    assert db.get(ShadowScoreRun, ready_id).status == "ready"
