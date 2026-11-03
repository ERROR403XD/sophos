import json
from pathlib import Path

import numpy as np
import pytest

from app.db.models import (BlindAnnotationPair, BlindAnnotationSession,
                           Face, FaceIdentity, FaceScore, FeatureCacheRun,
                           FeedbackEvent, IdentityFeatureCache,
                           PairComparison, PreferenceEvaluationRun, Video)
from app.services import (blind_annotations, feature_cache,
                          preference_evaluations)


def _identity(db, video_id, base_score, embedding):
    identity = FaceIdentity(video_id=video_id, n_samples=1,
                            mean_embedding=embedding)
    db.add(identity)
    db.flush()
    face = Face(video_id=video_id, identity_id=identity.id,
                quality_score=0.8, thumb_path=f"test/{identity.id}.jpg")
    db.add(face)
    db.flush()
    identity.rep_face_id = face.id
    db.add(FaceScore(identity_id=identity.id, base_score=base_score))
    return identity


def _model(tmp_path, db, version="v1"):
    from app.services.personalizer import dataset_id
    out = tmp_path / "personalizer"
    out.mkdir()
    rng = np.random.default_rng(7)
    np.savez(out / f"{version}.npz",
             w=rng.normal(0, .01, 514).astype(np.float32), b=np.float32(50),
             x_mean=np.zeros(514, dtype=np.float32),
             x_std=np.ones(514, dtype=np.float32),
             training_manifest=json.dumps({"schema": "training-objects-v1",
                 "dataset_id": dataset_id(db), "identity_ids": [],
                 "rating_ids": [], "pair_ids": []}))
    (out / f"{version}.meta.json").write_text(json.dumps({
        "version": version, "feature_dim": 514, "output": "linear",
        "feature_schema": "embedding512-base100-quality-v1",
        "label_schema": "score-only-v2"}), encoding="utf-8")
    return tmp_path


def _prepare(db):
    video = Video(path="/tmp/preference-eval.mp4",
                  filename="preference-eval.mp4", dir_path="/tmp",
                  status="done", duration_sec=10)
    db.add(video)
    db.flush()
    embeddings = [np.full(512, i, dtype=np.float32).tobytes() for i in range(4)]
    identities = [
        _identity(db, video.id, base, embedding)
        for base, embedding in zip([20.0, 40.0, 60.0, 80.0], embeddings)]
    db.commit()
    return identities


def test_preference_evaluation_reports_e0_e1_and_blocks_missing_features(db, tmp_path):
    identities = _prepare(db)
    session = blind_annotations.create_session(db, requested_pairs=2)
    pairs = db.query(BlindAnnotationPair).order_by(BlindAnnotationPair.id).all()
    answers = ["prefer_right", "prefer_left"]
    for pair, answer in zip(pairs, answers):
        blind_annotations.answer_pair(db, pair.id, answer)
    models_dir = _model(tmp_path, db)

    run = preference_evaluations.evaluate_model(db, models_dir, "v1")
    detail = preference_evaluations.run_detail(db, run)
    assert run.pair_cutoff_id == pairs[-1].id
    assert run.manifest and not json.loads(run.manifest)["score_exposure"]
    results = {item["experiment"]: item for item in detail["results"]}
    assert results["E0"]["pair_count"] == 2
    assert results["E0"]["correct_count"] <= 2
    assert results["E0"]["ci_low"] <= results["E0"]["accuracy"] <= results["E0"]["ci_high"]
    assert results["E1"]["pair_count"] == 2
    assert 0 <= results["E1"]["correct_count"] <= 2
    assert results["E2"]["status"] == "blocked"
    assert results["E3"]["status"] == "blocked"
    assert results["E4"]["status"] == "blocked"
    assert db.query(FeedbackEvent).count() == 0
    serialized = json.dumps(detail)
    assert "left_identity_id" not in serialized
    assert "right_identity_id" not in serialized
    assert "base_score" not in serialized


def test_preference_e2_e3_e4_train_only_nonblind_pairs(db, tmp_path):
    identities = _prepare(db)
    for winner, loser in [(0, 1), (1, 2), (2, 3), (0, 3), (1, 3), (2, 0),
                          (3, 1), (0, 2)]:
        db.add(PairComparison(winner_identity_id=identities[winner].id,
                              loser_identity_id=identities[loser].id))
    db.commit()
    session = blind_annotations.create_session(db, requested_pairs=2)
    pairs = db.query(BlindAnnotationPair).order_by(BlindAnnotationPair.id).all()
    for pair in pairs:
        blind_annotations.answer_pair(db, pair.id, "prefer_left")

    run = preference_evaluations.evaluate_model(db, _model(tmp_path, db), "v1")
    results = {item["experiment"]: item
               for item in preference_evaluations.run_detail(db, run)["results"]}
    for experiment in ("E2", "E3", "E4"):
        assert results[experiment]["status"] == "blocked", experiment
    manifest = json.loads(run.manifest)
    assert manifest["isolation"]["training_sample_count"] == 0


def test_preference_e2_e3_e4_train_isolated_models(db, tmp_path):
    from tests.test_feature_cache import DummyScorer
    from app.services import scoring_crops

    identities = _prepare(db)
    for identity in identities:
        face = db.get(Face, identity.rep_face_id)
        face.bbox_x1, face.bbox_y1, face.bbox_x2, face.bbox_y2 = 10, 10, 50, 50
        db.flush()
        scoring_crops.capture(db, identity, face,
                              np.full((64, 64, 3), identity.id % 2 * 255, dtype=np.uint8))
    db.commit()
    feature_cache.execute_run(db, feature_cache.create_run(db), DummyScorer())
    blind = blind_annotations.create_session(db, requested_pairs=1,
                                             pool_size=4)
    pair = blind_annotations.next_pair(db, blind.id)
    blind_ids = {pair.left_identity_id, pair.right_identity_id}
    non_blind = [identity for identity in identities
                 if identity.id not in blind_ids]
    assert len(non_blind) >= 2
    for _ in range(8):
        db.add(PairComparison(winner_identity_id=non_blind[1].id,
                              loser_identity_id=non_blind[0].id))
    db.commit()
    blind_annotations.answer_pair(db, pair.id, "prefer_left")

    run = preference_evaluations.evaluate_model(db, _model(tmp_path, db), "v1")
    results = {item["experiment"]: item
               for item in preference_evaluations.run_detail(db, run)["results"]}
    for experiment in ("E2", "E3", "E4"):
        assert results[experiment]["status"] == "ready", experiment
        assert results[experiment]["detail"]["training_pairs"] == 8
    assert json.loads(run.manifest)["isolation"]["training_sample_count"] == 8
    evidence = json.loads(run.manifest)["scut_feature_snapshot"]
    assert evidence["model_hash"] == feature_cache.model_hash()
    assert evidence["feature_schema"] == feature_cache.FEATURE_SCHEMA
    assert set(evidence["identities"]) == {str(identity.id) for identity in identities}
    stratified = json.loads(run.manifest)["stratified_pair_counts"]
    assert len(stratified) == 1
    assert list(stratified.values()) == [1]
    stratum = next(iter(stratified))
    assert stratum.startswith("same-base/") or stratum.startswith("mixed-base/")


def test_preference_e3_e4_block_when_feature_cache_is_missing(db, tmp_path):
    identities = _prepare(db)
    blind = blind_annotations.create_session(db, requested_pairs=1,
                                             pool_size=4)
    pair = blind_annotations.next_pair(db, blind.id)
    blind_ids = {pair.left_identity_id, pair.right_identity_id}
    non_blind = [identity for identity in identities
                 if identity.id not in blind_ids]
    for _ in range(8):
        db.add(PairComparison(winner_identity_id=non_blind[1].id,
                              loser_identity_id=non_blind[0].id))
    db.commit()
    blind_annotations.answer_pair(db, pair.id, "prefer_left")

    run = preference_evaluations.evaluate_model(db, _model(tmp_path, db), "v1")
    results = {item["experiment"]: item
               for item in preference_evaluations.run_detail(db, run)["results"]}
    assert results["E2"]["status"] == "ready"
    assert results["E3"]["status"] == "blocked"
    assert results["E3"]["detail"]["reason"] == "SCUT penultimate512 features are not available"
    assert results["E4"]["status"] == "blocked"
    assert results["E4"]["detail"]["reason"] == (
        "identification-plus-SCUT features are not available")


def test_preference_evaluation_api_persists_snapshot(client, db, tmp_path, monkeypatch):
    from app.config import settings

    _prepare(db)
    blind_annotations.create_session(db, requested_pairs=1)
    pair = blind_annotations.next_pair(db, db.query(BlindAnnotationSession)
                                       .order_by(BlindAnnotationSession.id.desc())
                                       .first().id)
    blind_annotations.answer_pair(db, pair.id, "prefer_right")
    models_dir = _model(tmp_path, db)
    monkeypatch.setattr(settings, "models_dir", models_dir)

    response = client.post("/api/preference-evaluations/runs",
                           json={"model_version": "v1"})
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "ready"
    assert len(body["results"]) == 5
    listed = client.get("/api/preference-evaluations/runs")
    assert listed.status_code == 200
    assert listed.json()["items"][0]["id"] == body["id"]
    assert listed.json()["items"][0]["manifest"]["answered_pair_count"] == 1
    assert db.query(PreferenceEvaluationRun).count() == 1
