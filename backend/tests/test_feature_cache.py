import json
from pathlib import Path

import numpy as np
import pytest

from app.config import settings
from app.db.models import FeatureCacheRun, IdentityFeatureCache
from app.services import feature_cache
from app.services.thumbs import save_thumb


class DummyScorer:
    def feature(self, image):
        return np.linspace(0, 1, 512, dtype=np.float32)


def _identity(db, video_id):
    from app.db.models import Face, FaceIdentity

    identity = FaceIdentity(video_id=video_id, n_samples=1)
    db.add(identity)
    db.flush()
    face = Face(video_id=video_id, identity_id=identity.id, timestamp_sec=1.0)
    db.add(face)
    db.flush()
    identity.rep_face_id = face.id
    assert save_thumb(identity.id, np.zeros((64, 64, 3), dtype=np.uint8))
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
    monkey_model = "dummy"
    original = feature_cache.model_hash
    feature_cache.model_hash = lambda: monkey_model
    try:
        result = feature_cache.execute_run(db, run, DummyScorer())
    finally:
        feature_cache.model_hash = original
    assert result["identities"] == 2
    assert run.status == "ready"
    assert db.query(IdentityFeatureCache).count() == 2
    result = feature_cache.execute_run(db, run, DummyScorer())
    assert result["identities"] == 2
    assert db.query(IdentityFeatureCache).count() == 2
