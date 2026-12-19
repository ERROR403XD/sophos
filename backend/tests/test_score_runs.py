import json

import numpy as np
import pytest
from sqlalchemy import func, select

from app.db.models import (
    Face,
    FaceIdentity,
    FaceScore,
    IdentityScoreRun,
    Video,
    VideoScore,
    VideoScoreRun,
)
from app.services import personalizer, score_runs
from unittest.mock import patch


def _identity(db, video, direction, base):
    face = Face(video_id=video.id, quality_score=0.8, timestamp_sec=0.0)
    db.add(face)
    db.flush()
    embedding = np.asarray(direction, dtype=np.float32)
    embedding /= np.linalg.norm(embedding)
    identity = FaceIdentity(
        video_id=video.id, rep_face_id=face.id, n_samples=2,
        mean_embedding=embedding.tobytes())
    db.add(identity)
    db.flush()
    face.identity_id = identity.id
    db.add(FaceScore(identity_id=identity.id, base_score=base,
                     base_model_version="base-v1"))
    db.commit()
    return identity


@pytest.fixture()
def run_data(db):
    video = Video(path="X:/score-run/v.mp4", filename="v.mp4",
                  dir_path=".", status="done")
    db.add(video)
    db.commit()
    identities = [
        _identity(db, video, [1, 0, 0, 0, 0, 0, 0, 0], 40),
        _identity(db, video, [0, 1, 0, 0, 0, 0, 0, 0], 90),
        _identity(db, video, [0, 0, 1, 0, 0, 0, 0, 0], 80),
    ]
    return video, identities


@pytest.fixture(autouse=True)
def feature_dim(monkeypatch):
    monkeypatch.setattr(personalizer, "FEATURE_DIM", 10)


@pytest.fixture()
def ready_model(tmp_path):
    out = tmp_path / "personalizer"
    out.mkdir(parents=True)
    weight = np.zeros(10, dtype=np.float32)
    weight[0], weight[1] = 80.0, 160.0
    np.savez(out / "v1.npz", w=weight, b=np.float32(0.0),
             x_mean=np.zeros(10, dtype=np.float32),
             x_std=np.ones(10, dtype=np.float32))
    (out / "v1.meta.json").write_text(json.dumps({
        "version": "v1", "output": "linear",
        "feature_schema": personalizer.FEATURE_SCHEMA_ID,
        "label_schema": personalizer.EXPECTED_LABEL_SCHEMA,
    }), encoding="utf-8")
    return tmp_path


def test_build_validate_and_materialize_score_run(db, run_data, ready_model):
    video, identities = run_data
    run = score_runs.build_score_run(db, ready_model, "v1")
    assert run.status == "ready"
    assert run.expected_identities == 3
    assert run.expected_videos == 1
    assert run.feature_schema == personalizer.FEATURE_SCHEMA_ID
    assert run.label_schema == personalizer.EXPECTED_LABEL_SCHEMA
    assert len(run.model_hash) == 64
    summary = json.loads(run.result_summary)
    assert summary["identity_count"] == 3
    assert summary["video_count"] == 1
    assert len(summary["identity_hash"]) == 64
    assert len(summary["video_hash"]) == 64

    result_rows = db.execute(select(IdentityScoreRun).where(
        IdentityScoreRun.run_id == run.id)).scalars().all()
    assert {row.identity_id for row in result_rows} == {
        identity.id for identity in identities}
    assert all(row.raw_score is not None and row.score is not None
               for row in result_rows)

    published = score_runs.materialize_run(db, run.id, expected_previous_run=None)
    assert published.status == "active"
    assert score_runs.active_run_id(db) == run.id
    assert personalizer.active_version(db) == "v1"
    for identity in identities:
        score = db.get(FaceScore, identity.id)
        assert score.pers_model_version == "v1"
        assert score.personalized_score is not None
    current_video = db.get(VideoScore, video.id)
    assert current_video.final_score == current_video.personalized_final
    assert current_video.score_model_version == f"pers:v1:run:{run.id}"
    assert current_video.identity_count == 3


def test_materialize_score_run_removes_stale_video_scores(
        db, run_data, ready_model):
    video, _identities = run_data
    stale_video = Video(path="X:/score-run/stale.mp4", filename="stale.mp4",
                        dir_path=".", status="done", identity_count=0)
    db.add(stale_video)
    db.flush()
    db.add(VideoScore(
        video_id=stale_video.id, final_score=99.99, base_final=99.99,
        personalized_final=99.99, identity_count=28,
        score_model_version="legacy:migration"))
    db.commit()
    assert db.get(VideoScore, stale_video.id) is not None

    run = score_runs.build_score_run(db, ready_model, "v1")
    published = score_runs.materialize_run(
        db, run.id, expected_previous_run=None)
    assert published.status == "active"
    assert db.get(VideoScore, stale_video.id) is None
    assert db.get(VideoScore, video.id) is not None


def test_score_run_activation_checks_expected_pointer_and_stale_input(
        db, run_data, ready_model):
    video, identities = run_data
    first = score_runs.build_score_run(db, ready_model, "v1")
    second = score_runs.build_score_run(db, ready_model, "v1")
    with pytest.raises(ValueError, match="active score run changed"):
        score_runs.materialize_run(db, first.id, expected_previous_run=999)

    score_runs.materialize_run(db, first.id, expected_previous_run=None)
    with pytest.raises(ValueError, match="active score run changed"):
        score_runs.materialize_run(db, second.id, expected_previous_run=None)

    third = score_runs.build_score_run(db, ready_model, "v1")
    _identity(db, video, [0, 0, 0, 1, 0, 0, 0, 0], 70)
    with pytest.raises(ValueError, match="input revision is stale"):
        score_runs.materialize_run(db, third.id, expected_previous_run=first.id)
    assert db.get(type(third), third.id).status == "ready"


def test_failed_candidate_and_post_publish_recompute_keep_active_snapshot(
        db, run_data, ready_model, monkeypatch):
    video, identities = run_data
    active = score_runs.build_score_run(db, ready_model, "v1")
    score_runs.materialize_run(db, active.id, expected_previous_run=None)
    published_identity_rows = {
        row.identity_id: row.personalized_score
        for row in db.execute(select(FaceScore)).scalars()}
    published_video = db.get(VideoScore, video.id)

    def fail_during_build(*args, **kwargs):
        raise RuntimeError("simulated score computation failure")

    monkeypatch.setattr(score_runs, "_build_video_results", fail_during_build)
    with pytest.raises(RuntimeError, match="simulated score computation failure"):
        score_runs.build_score_run(db, ready_model, "v1")
    monkeypatch.undo()

    db.expire_all()
    assert score_runs.active_run_id(db) == active.id
    assert db.get(VideoScore, video.id).final_score == published_video.final_score
    assert db.get(VideoScore, video.id).score_model_version == (
        published_video.score_model_version)
    assert {
        row.identity_id: row.personalized_score
        for row in db.execute(select(FaceScore)).scalars()
    } == published_identity_rows

    for score_row in db.execute(select(FaceScore)).scalars():
        score_row.base_score = 10.0
    db.commit()
    from app.services import aggregator
    aggregator.recompute_all(db)
    db.expire_all()
    current = db.get(VideoScore, video.id)
    assert current.final_score is None
    assert current.score_model_version == f"pending:v1:run:{active.id}"
    assert published_identity_rows == {
        row.identity_id: row.personalized_score
        for row in db.execute(select(FaceScore)).scalars()}


def test_legacy_registration_and_deactivation_pointer(
        db, run_data, ready_model):
    video, identities = run_data
    legacy = score_runs.build_legacy_run(db)
    assert legacy is not None and legacy.status == "active"
    assert score_runs.active_run_id(db) == legacy.id
    assert legacy.aggregation_version == score_runs.LEGACY_AGGREGATION_VERSION
    assert legacy.ranking_version == score_runs.LEGACY_RANKING_VERSION
    assert all(row.raw_score is None
               for row in db.execute(select(IdentityScoreRun)).scalars())
    assert score_runs.build_legacy_run(db).id == legacy.id

    run = score_runs.build_score_run(db, ready_model, "v1")
    published = score_runs.materialize_run(
        db, run.id, expected_previous_run=legacy.id)
    assert published.status == "active"
    assert legacy.status == "ready"

    from app.services import personalizer
    personalizer.deactivate(db)
    db.expire_all()
    assert score_runs.active_run_id(db) is None
    assert personalizer.active_version(db) is None
    assert published.status == "ready"
    assert all(row.personalized_score is None
               for row in db.execute(select(FaceScore)).scalars())
    current_video = db.get(VideoScore, video.id)
    assert current_video.final_score == current_video.base_final


@pytest.mark.parametrize("corruption", ["identity", "aggregate", "owner"])
def test_bad_candidate_cannot_replace_active_publication(db, ready_model, run_data, corruption):
    video, identities = run_data
    active = score_runs.build_score_run(db, ready_model, "v1")
    score_runs.materialize_run(db, active.id)
    candidate = score_runs.build_score_run(db, ready_model, "v1")
    if corruption == "identity":
        db.query(IdentityScoreRun).filter_by(run_id=candidate.id).first().score = float("inf")
    elif corruption == "aggregate":
        db.query(VideoScoreRun).filter_by(run_id=candidate.id).one().personalized_final = 101
    else:
        db.get(Face, identities[0].rep_face_id).identity_id = identities[1].id
    db.commit()
    with pytest.raises(ValueError):
        score_runs.materialize_run(db, candidate.id, expected_previous_run=active.id)
    db.rollback()
    assert score_runs.active_run_id(db) == active.id
    assert db.get(VideoScore, video.id).score_model_version == f"pers:v1:run:{active.id}"
