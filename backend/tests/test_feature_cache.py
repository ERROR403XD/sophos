import json
from pathlib import Path

import numpy as np
import pytest

from app.config import settings
from app.db.models import Face, FeatureCacheRun, IdentityFeatureCache, ScoringCrop, UserRating
from app.services import feature_cache, scoring_crops
from app.services.thumbs import save_thumb


class DummyScorer:
    def __init__(self):
        self.model_hash = feature_cache.model_hash()
        self.calls = 0

    def feature(self, image):
        self.calls += 1
        return np.linspace(0, 1, 512, dtype=np.float32) + float(image.mean()) / 255


def _identity(db, video_id, capture=True):
    from app.db.models import Face, FaceIdentity

    identity = FaceIdentity(video_id=video_id, n_samples=1)
    db.add(identity)
    db.flush()
    face = Face(video_id=video_id, identity_id=identity.id, timestamp_sec=1.0,
                bbox_x1=12, bbox_y1=16, bbox_x2=48, bbox_y2=54)
    db.add(face)
    db.flush()
    identity.rep_face_id = face.id
    assert save_thumb(identity.id, np.zeros((64, 64, 3), dtype=np.uint8))
    if capture:
        frame = np.random.default_rng(identity.id).integers(0, 256, (64, 64, 3), dtype=np.uint8)
        scoring_crops.capture(db, identity, face, frame)
    return identity


def _video(db):
    from app.db.models import Video

    video = Video(path="/tmp/feature-cache.mp4", filename="feature-cache.mp4",
                  dir_path="/tmp", status="done")
    db.add(video)
    db.commit()
    return video


def test_feature_cache_run_is_idempotent(db):
    video = _video(db)
    identities = [_identity(db, video.id) for _ in range(2)]
    db.commit()
    run = feature_cache.create_run(db)
    assert run.expected_identities == 2
    scorer = DummyScorer()
    result = feature_cache.execute_run(db, run, scorer)
    assert result["identities"] == 2
    assert run.status == "ready"
    assert db.query(IdentityFeatureCache).count() == 2
    result = feature_cache.execute_run(db, run, scorer)
    assert result["identities"] == 2
    assert db.query(IdentityFeatureCache).count() == 2
    assert feature_cache.create_run(db).id == run.id
    assert scorer.calls == 2
    assert set(feature_cache.latest_ready_features(db)) == {identity.id for identity in identities}


def test_cache_ignores_feedback_thumbnails_and_unrelated_additions(db):
    video = _video(db)
    identity = _identity(db, video.id)
    db.commit()
    scorer = DummyScorer()
    first = feature_cache.create_run(db)
    feature_cache.execute_run(db, first, scorer)
    db.add(UserRating(identity_id=identity.id, rating_type="thumbs", rating_value="like"))
    save_thumb(identity.id, np.ones((64, 64, 3), dtype=np.uint8))
    db.commit()
    assert feature_cache.create_run(db).id == first.id
    extra = _identity(db, video.id)
    db.commit()
    assert set(feature_cache.latest_ready_features(db)) == {identity.id}
    second = feature_cache.create_run(db)
    result = feature_cache.execute_run(db, second, scorer)
    assert result["reused"] == result["inferred"] == 1
    assert scorer.calls == 2
    assert set(feature_cache.latest_ready_features(db, [extra.id])) == {extra.id}


def test_changed_object_does_not_reuse_crop_or_affect_other_objects(db):
    video = _video(db)
    first, second = [_identity(db, video.id) for _ in range(2)]
    db.commit()
    scorer = DummyScorer()
    run = feature_cache.create_run(db)
    feature_cache.execute_run(db, run, scorer)
    face = db.get(Face, first.rep_face_id)
    face.bbox_x1 += 1
    db.commit()
    assert set(feature_cache.latest_ready_features(db)) == {second.id}
    incomplete = feature_cache.create_run(db)
    result = feature_cache.execute_run(db, incomplete, scorer)
    assert incomplete.status == "partial"
    assert result["missing"][0]["identity_id"] == first.id
    assert result["reused"] == 1 and result["inferred"] == 0
    scoring_crops.capture(db, first, face, np.zeros((64, 64, 3), dtype=np.uint8))
    db.commit()
    result = feature_cache.execute_run(db, feature_cache.create_run(db), scorer)
    assert result["reused"] == result["inferred"] == 1


@pytest.mark.parametrize("changed", ["model_hash", "PREPROCESS_VERSION", "FEATURE_SCHEMA"])
def test_model_or_preprocessing_change_invalidates_features(db, monkeypatch, changed):
    video = _video(db)
    _identity(db, video.id)
    db.commit()
    run = feature_cache.create_run(db)
    feature_cache.execute_run(db, run, DummyScorer())
    monkeypatch.setattr(feature_cache, changed, (lambda: "new-hash") if changed == "model_hash" else "new-version")
    assert feature_cache.latest_ready_features(db) == {}
    scorer = DummyScorer()
    next_run = feature_cache.create_run(db)
    assert next_run.id != run.id
    assert feature_cache.execute_run(db, next_run, scorer)["inferred"] == 1


def test_missing_crop_never_uses_thumbnail_or_legacy_cache(db):
    video = _video(db)
    identity = _identity(db, video.id, capture=False)
    db.commit()
    legacy = FeatureCacheRun(model_version="legacy", model_hash=feature_cache.model_hash(),
                             feature_schema="scut-penultimate512-v1", input_revision="old",
                             expected_identities=1, status="ready")
    db.add(legacy)
    db.flush()
    db.add(IdentityFeatureCache(run_id=legacy.id, identity_id=identity.id,
                               feature=np.zeros(512, dtype=np.float32).tobytes()))
    db.commit()
    assert feature_cache.latest_ready_features(db) == {}
    run = feature_cache.create_run(db)
    scorer = DummyScorer()
    result = feature_cache.execute_run(db, run, scorer)
    assert run.status == "partial"
    assert result["identities"] == scorer.calls == 0
    assert result["missing"][0]["missing"] == "scoring_crop_missing"


def test_crop_corruption_fails_closed_and_preserves_ready_run(db):
    video = _video(db)
    _identity(db, video.id)
    db.commit()
    first = feature_cache.create_run(db)
    scorer = DummyScorer()
    feature_cache.execute_run(db, first, scorer)
    _identity(db, video.id)
    db.commit()
    second = feature_cache.create_run(db)
    crop = db.query(ScoringCrop).first()
    scoring_crops.crop_path(crop).write_bytes(b"corrupt")
    assert crop.identity_id not in feature_cache.latest_ready_features(db)
    with pytest.raises(ValueError, match="hash mismatch"):
        feature_cache.execute_run(db, second, scorer)
    assert second.status == "failed" and first.status == "ready"


@pytest.mark.parametrize("mutate", ["unrelated", "used", "model"])
def test_run_freezes_inputs_without_rejecting_unrelated_new_objects(db, monkeypatch, mutate):
    video = _video(db)
    identity = _identity(db, video.id)
    db.commit()
    run = feature_cache.create_run(db)
    scorer = DummyScorer()

    def progress(done, total):
        if mutate == "unrelated":
            _identity(db, video.id)
        elif mutate == "used":
            db.get(Face, identity.rep_face_id).timestamp_sec += 1
        else:
            monkeypatch.setattr(feature_cache, "model_hash", lambda: "changed")
        db.commit()

    if mutate == "unrelated":
        assert feature_cache.execute_run(db, run, scorer, progress)["identities"] == 1
        assert run.status == "ready"
    else:
        with pytest.raises(ValueError, match="changed"):
            feature_cache.execute_run(db, run, scorer, progress)
        assert run.status == "failed"


def test_corrupt_cached_feature_is_recomputed(db):
    video = _video(db)
    _identity(db, video.id)
    db.commit()
    run = feature_cache.create_run(db)
    scorer = DummyScorer()
    feature_cache.execute_run(db, run, scorer)
    db.query(IdentityFeatureCache).first().feature = np.ones(512, dtype=np.float32).tobytes()
    db.commit()
    assert feature_cache.latest_ready_features(db) == {}
    next_run = feature_cache.create_run(db)
    assert next_run.id != run.id
    assert feature_cache.execute_run(db, next_run, scorer)["inferred"] == 1


def test_api_reports_partial_coverage_and_does_not_shortcut_changed_model(db, monkeypatch):
    from app.api import preference_evaluations as api
    from app.db.models import Job

    video = _video(db)
    _identity(db, video.id, capture=False)
    db.commit()
    run = feature_cache.create_run(db)
    feature_cache.execute_run(db, run, DummyScorer())
    response = api.start_feature_cache(db)
    assert response["job"] is None and response["status"] == "partial"
    assert response["cached_identities"] == 0 and response["expected_identities"] == 1
    monkeypatch.setattr(feature_cache, "model_hash", lambda: "changed")

    def submit(session, kind, params):
        job = Job(type=kind, status="queued", params=json.dumps(params), done=0, total=0)
        session.add(job)
        session.commit()
        return job

    monkeypatch.setattr(api.jobsvc, "submit_job", submit)
    response = api.start_feature_cache(db)
    assert response["job"] is not None and response["run_id"] != run.id
