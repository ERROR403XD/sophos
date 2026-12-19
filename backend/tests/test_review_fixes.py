"""20261013 审核修复：验证保护、发布原子性、隔离、任务与交互契约。"""
import hashlib
import json

import numpy as np
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.config import settings
from app.db.models import (Video, Face, FaceIdentity, FaceScore, UserRating,
                           BlindAnnotationPair, Job, ScoreRun, VideoScore,
                           PreferenceEvaluationResult, SourceRevision, MediaSource,
                           PairComparison, FeedbackEvent, KVSetting)
from app.services import (blind_annotations, personalizer, pipeline, score_runs,
                          preference_evaluations)


def seed(db, count=2):
    video = Video(path='/review/synthetic.mp4', filename='synthetic.mp4',
                  dir_path='/review', status='done', identity_count=count,
                  container='mp4', vcodec='h264', duration_sec=10)
    db.add(video)
    db.flush()
    ids = []
    for index in range(count):
        face = Face(video_id=video.id, quality_score=.8, timestamp_sec=float(index))
        db.add(face)
        db.flush()
        vector = np.zeros(512, dtype=np.float32)
        vector[index % 512] = 1
        identity = FaceIdentity(video_id=video.id, rep_face_id=face.id,
                                n_samples=2, mean_embedding=vector.tobytes())
        db.add(identity)
        db.flush()
        face.identity_id = identity.id
        db.add(FaceScore(identity_id=identity.id, base_score=50+index,
                         base_model_version='review-base'))
        ids.append(identity.id)
    db.commit()
    return video, ids


def model(tmp_path, version='v1', bias=0, manifest=None):
    target = tmp_path / 'models' / 'personalizer'
    target.mkdir(parents=True, exist_ok=True)
    weights = np.zeros(514, dtype=np.float32)
    weights[0] = 1
    np.savez(target / f'{version}.npz', w=weights, b=np.float32(bias),
             x_mean=np.zeros(514, dtype=np.float32), x_std=np.ones(514, dtype=np.float32),
             **({"training_manifest": json.dumps(manifest)} if manifest is not None else {}))
    (target / f'{version}.meta.json').write_text(json.dumps({
        'version': version, 'output': 'linear',
        'feature_schema': personalizer.FEATURE_SCHEMA_ID,
        'label_schema': personalizer.EXPECTED_LABEL_SCHEMA}))
    return target.parent



def manifest(db, identities=()):
    return {"schema": "training-objects-v1", "dataset_id": personalizer.dataset_id(db),
            "identity_ids": list(identities), "rating_ids": [], "pair_ids": []}


def evaluate(db, directory, answer="prefer_left"):
    batch = blind_annotations.create_session(db, requested_pairs=1)
    pair = blind_annotations.next_pair(db, batch.id)
    if answer is not None:
        blind_annotations.answer_pair(db, pair.id, answer)
    return preference_evaluations.evaluate_model(db, directory, "v1")


@pytest.mark.parametrize("answer", [None, "prefer_left", "skip"])
def test_blind_objects_protected_before_and_after_answer(db, answer):
    from app.api.process import _protected_video_ids
    video, ids = seed(db)
    batch = blind_annotations.create_session(db, requested_pairs=1)
    pair = blind_annotations.next_pair(db, batch.id)
    if answer:
        blind_annotations.answer_pair(db, pair.id, answer)
    assert _protected_video_ids(db, [video.id]) == {video.id}
    with pytest.raises(RuntimeError, match="refusing"):
        pipeline._reset_video_faces(db, video.id, force_refresh=True)
    assert set(db.execute(select(FaceIdentity.id)).scalars()) == set(ids)
    assert db.get(BlindAnnotationPair, pair.id).answer == answer


@pytest.mark.parametrize("change", ["identity", "base", "quality", "embedding", "pointer"])
def test_activation_rejects_stale_inputs_preserving_published_scores(db, tmp_path, monkeypatch, change):
    video, ids = seed(db)
    directory = model(tmp_path)
    model(tmp_path, "v2", 1)
    personalizer.activate(db, directory, "v1")
    previous_run = score_runs.active_run_id(db)
    old_scores = db.execute(select(FaceScore.identity_id, FaceScore.personalized_score,
                                  FaceScore.pers_model_version)).all()
    old_video_score = db.get(VideoScore, video.id).final_score
    original_build = score_runs.build_score_run

    def build_then_change(session, models_dir, version, **kwargs):
        run = original_build(session, models_dir, version, **kwargs)
        if change == "identity":
            session.add(FaceIdentity(video_id=video.id, n_samples=2,
                                    mean_embedding=np.ones(512, dtype=np.float32).tobytes()))
        elif change == "base":
            session.query(FaceScore).filter_by(identity_id=ids[0]).one().base_score += 1
        elif change == "quality":
            session.get(Face, session.get(FaceIdentity, ids[0]).rep_face_id).quality_score -= .1
        elif change == "embedding":
            session.get(FaceIdentity, ids[0]).mean_embedding = np.ones(512, dtype=np.float32).tobytes()
        else:
            score_runs._set_active_run(session, 999)
        session.commit()
        return run

    monkeypatch.setattr(score_runs, "build_score_run", build_then_change)
    with pytest.raises(ValueError, match="stale|changed"):
        personalizer.activate(db, directory, "v2")
    assert personalizer.active_version(db) == "v1"
    assert score_runs.active_run_id(db) == (999 if change == "pointer" else previous_run)
    assert db.execute(select(FaceScore.identity_id, FaceScore.personalized_score,
                             FaceScore.pers_model_version)).all() == old_scores
    assert db.get(VideoScore, video.id).final_score == old_video_score


@pytest.mark.parametrize("answer", [None, "tie", "unclear", "skip", "no_batch"])
def test_zero_effective_e0_blocks_activation(db, tmp_path, monkeypatch, answer):
    from app.api.train import activate_version
    seed(db)
    directory = model(tmp_path, manifest=manifest(db))
    monkeypatch.setattr(settings, "models_dir", directory)
    run = (preference_evaluations.evaluate_model(db, directory, "v1") if answer == "no_batch"
           else evaluate(db, directory, answer))
    e0 = db.execute(select(PreferenceEvaluationResult).where(
        PreferenceEvaluationResult.run_id == run.id,
        PreferenceEvaluationResult.experiment == "E0")).scalar_one()
    assert run.status == e0.status == "blocked"
    assert e0.pair_count == 0 and e0.accuracy is None
    with pytest.raises(HTTPException) as error:
        activate_version("v1", run.id, db)
    assert error.value.status_code == 409
    assert db.query(Job).filter_by(type="activate").count() == 0


def test_worker_refuses_previously_queued_legacy_evaluation(db, tmp_path, monkeypatch):
    seed(db)
    provenance = manifest(db)
    directory = model(tmp_path, manifest=provenance)
    monkeypatch.setattr(settings, "models_dir", directory)
    run = evaluate(db, directory)
    params = {"version": "v1", "evaluation_run_id": run.id, "model_hash": run.model_hash}
    job = Job(type="activate", status="queued", params=json.dumps(params))
    db.add(job)
    db.commit()
    with pytest.raises(ValueError, match="双基线"):
        pipeline.activate_handler(db, job, params)
    assert score_runs.active_run_id(db) is None
    assert personalizer.active_version(db) is None
    assert all(row.personalized_score is None for row in db.query(FaceScore))


def test_historical_training_overlap_is_not_independent(db, tmp_path):
    _, ids = seed(db, 22)
    for index, iid in enumerate(ids):
        db.add(UserRating(identity_id=iid, rating_type="score", rating_value=str(index % 10 + 1)))
    db.commit()
    directory = tmp_path / "models"
    trained = personalizer.train(db, directory)
    loaded = personalizer._load(directory, trained["version"])
    assert set(loaded["training_manifest"]["identity_ids"]) == set(ids)
    assert len(loaded["training_manifest"]["rating_ids"]) == 22
    run = evaluate(db, directory)
    assert run.status == "blocked"
    assert json.loads(run.manifest)["isolation"]["overlap_identity_count"] == 2
    data = personalizer.build_training_set(db)
    reserved = db.query(BlindAnnotationPair).first()
    assert not {reserved.left_identity_id, reserved.right_identity_id}.intersection(
        data["training_manifest"]["identity_ids"])


def test_pending_pairs_reserved_and_provenance_survives_import(db, tmp_path):
    _, ids = seed(db, 22)
    for iid in ids:
        db.add(UserRating(identity_id=iid, rating_type="score", rating_value="8"))
    db.commit()
    batch = blind_annotations.create_session(db, requested_pairs=1)
    pair = blind_annotations.next_pair(db, batch.id)
    personalizer.train(db, tmp_path)
    trained = personalizer._load(tmp_path, "v1")
    assert set(trained["training_manifest"]["identity_ids"]) == set(ids) - {
        pair.left_identity_id, pair.right_identity_id}
    payload, _ = personalizer.export_version(tmp_path, "v1")
    personalizer.import_version(tmp_path, payload)
    assert personalizer._load(tmp_path, "v2")["training_manifest"] == trained["training_manifest"]
    blind_annotations.answer_pair(db, pair.id, "prefer_left")
    assert preference_evaluations.evaluate_model(db, tmp_path, "v2").status == "ready"


@pytest.mark.parametrize("provenance", ["missing", "other_dataset"])
def test_unverifiable_provenance_blocks_evaluation(db, tmp_path, provenance):
    seed(db)
    contract = manifest(db)
    if provenance == "other_dataset":
        contract["dataset_id"] = "another-library"
    directory = model(tmp_path, manifest=contract if provenance != "missing" else None)
    run = evaluate(db, directory)
    assert run.status == "blocked"
    assert not json.loads(run.manifest)["isolation"]["verified"]


def test_shadow_new_video_and_explicit_batch_schedule_all_once(db, monkeypatch):
    from app.api import shadow
    video, ids = seed(db)
    video2 = Video(path="/review/second.mp4", filename="second.mp4", dir_path="/review", status="done")
    db.add(video2)
    db.flush()
    db.add(FaceIdentity(video_id=video2.id, n_samples=2))
    db.commit()
    monkeypatch.setattr(shadow.shadow_extraction, "_model_manifest", lambda: {})
    result = shadow.start(shadow.ShadowStart(video_ids=[video.id, video2.id, video.id]), db)
    jobs = db.query(Job).filter_by(type="shadow_extract").all()
    assert len(result["runs"]) == len(result["jobs"]) == len(jobs) == 2
    assert {json.loads(job.params)["run_id"] for job in jobs} == {r["id"] for r in result["runs"]}
    assert db.query(MediaSource).count() == db.query(SourceRevision).count() == 2


def test_source_revision_idempotent_and_can_return_to_old_content(db):
    from app.services.source_revisions import ensure_video_revision
    video, _ = seed(db)
    original = ensure_video_revision(db, video).id
    video.size_bytes = 123
    changed = ensure_video_revision(db, video).id
    assert original != changed
    assert ensure_video_revision(db, video).id == changed
    video.size_bytes = None
    assert ensure_video_revision(db, video).id == original
    db.commit()
    assert db.query(SourceRevision).filter_by(is_current=1).one().id == original


def test_blind_preview_omits_predictions_and_feedback(client, db):
    _, ids = seed(db)
    batch = blind_annotations.create_session(db, requested_pairs=1)
    pair = blind_annotations.next_pair(db, batch.id)
    response = client.get(f"/api/blind/pairs/{pair.id}/preview/left")
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 2
    for item in items:
        assert set(item) == {"id", "video_id", "video_filename", "stream_url", "metadata_url",
                             "hls_url", "stream_mode", "duration_sec", "rep_thumb", "timestamp_sec", "n_samples"}


def test_pair_request_retry_and_undo_do_not_duplicate_feedback(client, db):
    _, ids = seed(db)
    body = {"winner_id": ids[0], "loser_id": ids[1], "request_id": "operation-1"}
    for _ in range(2):
        assert client.post("/api/faces/pair/compare", json=body).status_code == 200
    assert db.query(PairComparison).count() == 1
    assert db.query(FeedbackEvent).filter_by(event_type="pair").count() == 1
    assert client.post("/api/faces/pair/compare", json={
        **body, "winner_id": ids[1], "loser_id": ids[0]}).status_code == 409
    assert client.post("/api/faces/undo").status_code == 200
    assert client.post("/api/faces/pair/compare", json=body).status_code == 200
    assert db.query(PairComparison).count() == 0
    assert client.post("/api/faces/pair/compare", json={**body, "request_id": "operation-2"}).status_code == 200
    assert db.query(PairComparison).count() == 1


def test_personal_score_sort_orders_across_pages(client, db, tmp_path):
    for index, direction in enumerate([1., 3., 2.]):
        video = Video(path=f"/review/{index}.mp4", filename=f"{index}.mp4", dir_path="/review",
                      status="done", container="mp4")
        db.add(video)
        db.flush()
        face = Face(video_id=video.id, quality_score=0.8)
        db.add(face)
        db.flush()
        vector = np.zeros(512, dtype=np.float32)
        vector[0] = direction
        identity = FaceIdentity(video_id=video.id, rep_face_id=face.id, n_samples=1,
                                mean_embedding=vector.tobytes())
        db.add(identity)
        db.flush()
        face.identity_id = identity.id
        db.add(FaceScore(identity_id=identity.id, base_score=100 - direction))
    db.commit()
    personalizer.activate(db, model(tmp_path), "v1")
    for row in db.query(VideoScore):
        row.final_score = 100 - row.personalized_final
    db.commit()
    actual = []
    for page in range(1, 4):
        response = client.get("/api/videos", params={"sort": "personalized_final", "order": "asc",
                                                    "page": page, "page_size": 1})
        actual.append(response.json()["items"][0]["personalized_final"])
    assert actual == [0.01, 50., 99.99]


@pytest.mark.parametrize("invalid", ["legacy_evaluation", "zero_count", "nonfinite", "unverified"])
def test_gate_rechecks_e0_contract_even_when_run_says_ready(db, tmp_path, invalid):
    seed(db)
    directory = model(tmp_path, manifest=manifest(db))
    run = evaluate(db, directory)
    assert run.status == "ready"
    e0 = db.query(PreferenceEvaluationResult).filter_by(run_id=run.id, experiment="E0").one()
    if invalid == "legacy_evaluation":
        run.evaluation_version = "preference-eval-v1"
    elif invalid == "zero_count":
        e0.pair_count = 0
    elif invalid == "nonfinite":
        e0.accuracy = float("inf")
    else:
        data = json.loads(run.manifest)
        data["isolation"]["verified"] = False
        run.manifest = json.dumps(data)
    db.commit()
    with pytest.raises(ValueError):
        preference_evaluations.require_activation_evaluation(db, "v1", run.model_hash, run.id)


def test_publication_midwrite_failure_rolls_back_scores_and_both_pointers(db, tmp_path, monkeypatch):
    video, ids = seed(db)
    directory = model(tmp_path)
    model(tmp_path, "v2", 123)
    personalizer.activate(db, directory, "v1")
    previous = score_runs.active_run_id(db)
    old_scores = db.execute(select(FaceScore.personalized_score, FaceScore.pers_model_version)).all()
    def fail_pointer(*args):
        raise RuntimeError("simulated mid-publication failure")
    monkeypatch.setattr(score_runs, "_set_active_run", fail_pointer)
    with pytest.raises(RuntimeError, match="mid-publication"):
        personalizer.activate(db, directory, "v2")
    assert personalizer.active_version(db) == "v1"
    assert score_runs.active_run_id(db) == previous
    assert db.get(ScoreRun, previous).status == "active"
    assert db.execute(select(FaceScore.personalized_score, FaceScore.pers_model_version)).all() == old_scores
    assert "pers:v1:" in db.get(VideoScore, video.id).score_model_version


def test_publication_holds_database_write_lock_during_validation(db, tmp_path):
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    seed(db)
    directory = model(tmp_path)
    run = score_runs.build_score_run(db, directory, "v1")
    database = db.get_bind().url.database
    def competing_writer():
        with sqlite3.connect(database, timeout=.05) as connection:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                connection.execute("UPDATE face_score SET base_score = base_score + 1")
    def while_validating():
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(competing_writer).result(timeout=3)
    score_runs.materialize_run(db, run.id, before_publish=while_validating)
    assert score_runs.active_run_id(db) == run.id


def test_concurrent_comparison_retries_write_one_event(client, db):
    from concurrent.futures import ThreadPoolExecutor
    _, ids = seed(db)
    body = {"winner_id": ids[0], "loser_id": ids[1], "request_id": "parallel-retry"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: client.post("/api/faces/pair/compare", json=body), range(2)))
    assert [r.status_code for r in responses] == [200, 200]
    assert db.query(PairComparison).count() == 1
    assert db.query(FeedbackEvent).filter_by(event_type="pair").count() == 1



def test_legacy_blind_answers_participate_in_new_independent_evaluation(db, tmp_path):
    seed(db)
    directory = model(tmp_path, manifest=manifest(db))
    batch = blind_annotations.create_session(db, requested_pairs=1)
    pair = blind_annotations.next_pair(db, batch.id)
    blind_annotations.answer_pair(db, pair.id, "prefer_left")
    batch.manifest = json.dumps({"sampling_version": "blind-random-v1"})
    db.commit()
    run = preference_evaluations.evaluate_model(db, directory, "v1")
    assert run.status == "ready"
    assert json.loads(run.manifest)["answered_pair_count"] == 1
    e0 = db.query(PreferenceEvaluationResult).filter_by(run_id=run.id, experiment="E0").one()
    assert e0.status == "ready" and e0.pair_count == 1
    assert db.get(BlindAnnotationPair, pair.id).answer == "prefer_left"
    with pytest.raises(ValueError, match="双基线"):
        preference_evaluations.require_activation_evaluation(db, "v1", run.model_hash, run.id)
    combined = evaluate(db, directory)
    assert combined.status == "ready"
    assert json.loads(combined.manifest)["answered_pair_count"] == 2
