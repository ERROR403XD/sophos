import json
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api import videos
from app.db.models import (Face, FaceIdentity, FaceScore, IdentityScoreRun,
                           IncrementalIdentityScore, KVSetting, Video, VideoScore,
                           VideoScoreRun)
from app.services import aggregator, incremental_scores, personalizer, score_runs, scoring_inputs


def add_identity(db, position, base=50.0):
    video = Video(path=f"/synthetic/{position}.mp4", filename=f"{position}.mp4",
                  dir_path="/synthetic", status="done", container="mp4", vcodec="h264")
    db.add(video)
    db.flush()
    face = Face(video_id=video.id, quality_score=0.8)
    db.add(face)
    db.flush()
    embedding = np.zeros(512, dtype=np.float32)
    embedding[0] = position
    identity = FaceIdentity(video_id=video.id, rep_face_id=face.id, n_samples=2,
                            mean_embedding=embedding.tobytes())
    db.add(identity)
    db.flush()
    face.identity_id = identity.id
    db.add(FaceScore(identity_id=identity.id, base_score=base, base_model_version="synthetic"))
    db.commit()
    return identity


def write_model(directory: Path, version="v1", weight=1.0):
    output = directory / "personalizer"
    output.mkdir(exist_ok=True)
    weights = np.zeros(514, dtype=np.float32)
    weights[0] = weight
    np.savez(output / f"{version}.npz", w=weights, b=np.float32(0),
             x_mean=np.zeros(514, dtype=np.float32), x_std=np.ones(514, dtype=np.float32))
    (output / f"{version}.meta.json").write_text(json.dumps({
        "feature_schema": personalizer.FEATURE_SCHEMA_ID,
        "label_schema": personalizer.EXPECTED_LABEL_SCHEMA, "output": "linear"}))


@pytest.fixture()
def published(db, tmp_path):
    identities = [add_identity(db, position) for position in (1, 3, 5)]
    write_model(tmp_path)
    info = personalizer.activate(db, tmp_path, "v1")
    return tmp_path, info["score_run_id"], identities


def snapshot_rows(db, run_id):
    return (db.execute(select(IdentityScoreRun).where(IdentityScoreRun.run_id == run_id)).scalars().all(),
            db.execute(select(VideoScoreRun).where(VideoScoreRun.run_id == run_id)).scalars().all())


def serialized_snapshot(db, run_id):
    return [[{column.name: getattr(row, column.name) for column in row.__table__.columns}
             for row in rows] for rows in snapshot_rows(db, run_id)]


def test_new_identity_uses_fixed_publication_reference_and_is_idempotent(db, published):
    models, run_id, originals = published
    frozen = serialized_snapshot(db, run_id)
    old_scores = [db.query(FaceScore).filter_by(identity_id=identity.id).one().personalized_score
                  for identity in originals]
    added = add_identity(db, 2, base=99)
    result = incremental_scores.score_video(db, models, added.video_id)
    score = db.query(FaceScore).filter_by(identity_id=added.id).one()
    assert result["ready"] == 1
    assert score.personalized_score == pytest.approx(25.005)
    assert score.pers_run_id == run_id
    assert score.base_score == 99
    assert db.get(VideoScore, added.video_id).final_score == 25.0
    assert incremental_scores.score_video(db, models, added.video_id)["unchanged"] == 1
    assert db.query(IncrementalIdentityScore).count() == 1
    assert db.query(IncrementalIdentityScore).one().attempts == 1
    assert serialized_snapshot(db, run_id) == frozen
    assert [db.query(FaceScore).filter_by(identity_id=identity.id).one().personalized_score
            for identity in originals] == old_scores


def test_failure_is_visible_retriable_and_never_falls_back_in_personal_sort(db, published, monkeypatch):
    models, run_id, _ = published
    added = add_identity(db, 2, base=99)
    original = scoring_inputs.predict

    def fail(*arguments):
        raise RuntimeError("temporary inference failure")

    monkeypatch.setattr(scoring_inputs, "predict", fail)
    assert incremental_scores.score_video(db, models, added.video_id)["failed"] == 1
    record = db.query(IncrementalIdentityScore).one()
    assert record.status == "failed" and record.attempts == 1
    video_score = db.get(VideoScore, added.video_id)
    assert video_score.base_final == 99 and video_score.final_score is None
    listing = videos.list_videos(db=db)
    assert listing["items"][-1]["id"] == added.video_id
    assert listing["items"][-1]["score_status"] == "pending"
    assert listing["items"][-1]["final_score"] is None
    base_listing = videos.list_videos(sort="base_final", db=db)
    assert base_listing["items"][0]["id"] == added.video_id
    monkeypatch.setattr(scoring_inputs, "predict", original)
    assert incremental_scores.score_video(db, models, added.video_id)["ready"] == 1
    assert record.status == "ready" and record.attempts == 2
    assert videos.get_video(added.video_id, db=db)["score_reference_run_id"] == run_id


def test_model_switch_during_inference_never_publishes_old_version(db, published):
    models, run_id, _ = published
    added = add_identity(db, 2)
    added_id = added.id
    write_model(models, "v2", -1)

    def switch():
        with Session(db.bind) as concurrent:
            personalizer.activate(concurrent, models, "v2")

    result = incremental_scores.score_identities(db, models, [added_id], before_publish=switch)
    assert result["stale"] == 1
    assert score_runs.active_run_id(db) != run_id
    assert personalizer.active_version(db) == "v2"
    assert db.query(FaceScore).filter_by(identity_id=added_id).one().pers_model_version == "v2"
    assert db.query(IncrementalIdentityScore).count() == 0


def test_feature_change_during_inference_rejects_stale_result_then_retries(db, published):
    models, _, _ = published
    added = add_identity(db, 2)
    identity_id = added.id

    def change():
        with Session(db.bind) as concurrent:
            identity = concurrent.get(FaceIdentity, identity_id)
            values = np.zeros(512, dtype=np.float32)
            values[0] = 4
            identity.mean_embedding = values.tobytes()
            concurrent.commit()

    assert incremental_scores.score_identities(db, models, [identity_id], before_publish=change)["stale"] == 1
    assert db.query(IncrementalIdentityScore).count() == 0
    assert incremental_scores.score_identities(db, models, [identity_id])["ready"] == 1
    assert db.query(FaceScore).filter_by(identity_id=identity_id).one().personalized_score == 74.995


def test_reextracted_input_creates_new_revision_without_mutating_history(db, published):
    models, run_id, _ = published
    added = add_identity(db, 2)
    incremental_scores.score_video(db, models, added.video_id)
    first = db.query(IncrementalIdentityScore).one()
    first_revision, first_score = first.input_revision, first.score
    db.get(Face, added.rep_face_id).quality_score = 0.5
    db.commit()
    assert aggregator.recompute_video(db, added.video_id)["final"] is None
    assert incremental_scores.score_video(db, models, added.video_id)["ready"] == 1
    assert db.query(IncrementalIdentityScore).count() == 2
    old = db.get(IncrementalIdentityScore, (run_id, added.id, first_revision))
    assert old.score == first_score and old.attempts == 1


def test_missing_embedding_is_explicit_and_recovers_when_features_arrive(db, published):
    models, _, _ = published
    added = add_identity(db, 2)
    original = added.mean_embedding
    added.mean_embedding = b"invalid"
    db.commit()
    assert incremental_scores.score_video(db, models, added.video_id)["missing"] == 1
    assert incremental_scores.score_video(db, models, added.video_id)["missing"] == 1
    assert db.query(IncrementalIdentityScore).one().attempts == 1
    assert db.get(VideoScore, added.video_id).final_score is None
    added.mean_embedding = original
    db.commit()
    assert incremental_scores.score_video(db, models, added.video_id)["ready"] == 1


def test_changed_model_file_between_inference_and_publish_is_rejected(db, published):
    models, _, _ = published
    added = add_identity(db, 2)
    model_path = models / "personalizer/v1.npz"
    original = model_path.read_bytes()

    def replace():
        model_path.write_bytes(original + b"changed")

    assert incremental_scores.score_identities(db, models, [added.id], before_publish=replace)["failed"] == 1
    assert db.query(FaceScore).filter_by(identity_id=added.id).one().personalized_score is None
    model_path.write_bytes(original)
    assert incremental_scores.score_video(db, models, added.video_id)["ready"] == 1


def test_failed_aggregation_rolls_back_identity_and_retry_record(db, published, monkeypatch):
    models, _, _ = published
    added = add_identity(db, 2)
    original = aggregator.recompute_video

    def fail(*arguments, **keywords):
        raise RuntimeError("aggregation failure")

    monkeypatch.setattr(aggregator, "recompute_video", fail)
    with pytest.raises(RuntimeError, match="aggregation failure"):
        incremental_scores.score_video(db, models, added.video_id)
    assert db.query(IncrementalIdentityScore).count() == 0
    assert db.query(FaceScore).filter_by(identity_id=added.id).one().personalized_score is None
    monkeypatch.setattr(aggregator, "recompute_video", original)
    assert incremental_scores.score_video(db, models, added.video_id)["ready"] == 1


def test_reconciliation_survives_session_restart_and_wraps_to_changed_objects(db, published):
    models, run_id, originals = published
    added = add_identity(db, 2)
    assert incremental_scores.reconcile_batch(db, models, limit=2)["scanned"] == 2
    with Session(db.bind) as restarted:
        result = incremental_scores.reconcile_batch(restarted, models, limit=2)
        assert result["ready"] == 1
    db.expire_all()
    assert db.query(FaceScore).filter_by(identity_id=added.id).one().pers_run_id == run_id
    face = db.get(Face, originals[0].rep_face_id)
    face.quality_score = 0.5
    db.commit()
    assert incremental_scores.reconcile_batch(db, models, limit=2)["scanned"] == 0
    assert incremental_scores.reconcile_batch(db, models, limit=2)["ready"] == 1


def test_api_hides_legacy_mixed_and_stale_model_scores_during_backfill(db, published):
    _, run_id, _ = published
    added = add_identity(db, 2, base=99)
    db.add(VideoScore(video_id=added.video_id, final_score=99, base_final=99,
                      personalized_final=98, score_model_version="base:synthetic"))
    db.commit()
    item = videos.get_video(added.video_id, db=db)
    assert item["final_score"] is None and item["personalized_final"] is None
    assert item["score_semantics"] == "mean-topk-reference-percentile"
    db.get(VideoScore, added.video_id).score_model_version = f"pers:v2:run:{run_id}"
    db.commit()
    assert videos.get_video(added.video_id, db=db)["final_score"] is None


def test_reference_ties_and_extrapolation_preserve_frozen_percentiles():
    reference = (np.array([0.0, 1.0]), np.array([25.005, 99.99]))
    assert incremental_scores.calibrated_score(0, reference) == 25.005
    assert incremental_scores.calibrated_score(0.5, reference) == 62.4975
    assert incremental_scores.calibrated_score(-1, reference) == 0.01
    assert incremental_scores.calibrated_score(2, reference) == 99.99


def test_restore_published_pointer_preserves_snapshot_and_rescores_new_objects(db, published):
    models, first_run, originals = published
    frozen = serialized_snapshot(db, first_run)
    added = add_identity(db, 2)
    write_model(models, "v2", -1)
    next_run = personalizer.activate(db, models, "v2")["score_run_id"]
    score_runs.restore_run(db, models, first_run, expected_previous_run=next_run)
    assert score_runs.active_run_id(db) == first_run
    assert personalizer.active_version(db) == "v1"
    assert db.get(VideoScore, added.video_id).final_score is None
    assert all(db.get(VideoScore, identity.video_id).final_score is not None for identity in originals)
    assert incremental_scores.score_video(db, models, added.video_id)["ready"] == 1
    assert serialized_snapshot(db, first_run) == frozen


def test_restore_rejects_changed_pointer_and_never_published_candidate(db, published):
    models, first_run, _ = published
    candidate = score_runs.build_score_run(db, models, "v1")
    with pytest.raises(ValueError, match="previously published"):
        score_runs.restore_run(db, models, candidate.id, expected_previous_run=first_run)
    with pytest.raises(ValueError, match="active score run changed"):
        score_runs.restore_run(db, models, first_run, expected_previous_run=first_run + 100)
    assert score_runs.active_run_id(db) == first_run


def test_two_scorers_racing_on_same_revision_create_one_success_record(db, published):
    models, _, _ = published
    added = add_identity(db, 2)
    identity_id = added.id

    def competing_scorer():
        with Session(db.bind) as concurrent:
            assert incremental_scores.score_identities(concurrent, models, [identity_id])["ready"] == 1

    assert incremental_scores.score_identities(db, models, [identity_id], before_publish=competing_scorer)["ready"] == 1
    assert db.query(IncrementalIdentityScore).count() == 1
    assert db.query(IncrementalIdentityScore).one().attempts == 1


def test_pipeline_scores_new_identity_without_another_activation(db, published, tmp_path, monkeypatch):
    import cv2
    from types import SimpleNamespace
    from app.config import settings
    from app.services import pipeline
    from app.services.face_engine import FaceSample

    models, run_id, _ = published
    monkeypatch.setattr(settings, "models_dir", models)
    monkeypatch.setattr(settings, "phase_resample_enabled", False)
    frame = tmp_path / "placeholder.png"
    cv2.imwrite(str(frame), np.zeros((256, 256, 3), dtype=np.uint8))
    embedding = np.zeros(512, dtype=np.float32)
    embedding[0] = 1
    sample = FaceSample(bbox=(40, 40, 180, 180), det_score=0.99, quality_score=0.9,
        female_prob=0.99, timestamp_sec=0, aligned=np.zeros((112, 112, 3), dtype=np.uint8),
        embedding=embedding, pose_yaw=0, pose_pitch=0, pose_class="frontal", occlusion_score=0,
        clip_female_prob=0.99, clip_profile_prob=0.01)
    engine = SimpleNamespace(process_frame=lambda *arguments, **keywords: [sample])
    scorer = SimpleNamespace(version="synthetic", score=lambda *arguments: 60)
    monkeypatch.setattr(pipeline, "get_scorer", lambda: scorer)
    monkeypatch.setattr(pipeline.frame_sampler, "sample_frames", lambda *arguments, **keywords: [frame])
    video = Video(path="/synthetic/new.mp4", filename="new.mp4", dir_path="/synthetic", status="pending")
    db.add(video)
    db.commit()
    outcome = pipeline._process_video(db, engine, video)
    assert outcome["identities"] == 1
    identity = db.query(FaceIdentity).filter_by(video_id=video.id).one()
    score = db.query(FaceScore).filter_by(identity_id=identity.id).one()
    assert score.pers_run_id == run_id and score.personalized_score is not None
    assert db.get(VideoScore, video.id).final_score is not None


def test_automation_tick_recovers_pending_scores_without_auto_scan(db, published, monkeypatch):
    from app.config import settings
    from app.services import automation, runtime_settings

    models, run_id, _ = published
    monkeypatch.setattr(settings, "models_dir", models)
    runtime_settings.set_values(db, {"auto_scan_enabled": False, "auto_process_enabled": False,
                                     "db_auto_vacuum_enabled": False})
    added = add_identity(db, 2)
    assert automation.tick()["incremental_scores"] is True
    db.expire_all()
    assert db.query(FaceScore).filter_by(identity_id=added.id).one().pers_run_id == run_id


def test_restore_api_uses_queued_publication_handler(client, db, published, monkeypatch):
    import time
    from app.config import settings

    models, run_id, _ = published
    write_model(models, "v2", -1)
    personalizer.activate(db, models, "v2")
    monkeypatch.setattr(settings, "models_dir", models)
    assert any(row["id"] == run_id for row in client.get("/api/train/score-runs").json()["items"])
    response = client.post(f"/api/train/restore-score-run/{run_id}")
    assert response.status_code == 202
    job_id = response.json()["job"]["id"]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "failed"):
            break
        time.sleep(0.05)
    assert job["status"] == "done", job.get("error")
    db.expire_all()
    assert score_runs.active_run_id(db) == run_id


@pytest.mark.parametrize("change", [
    "quality", "base", "embedding", "zero_embedding", "missing_rep", "wrong_rep",
    "deleted", "revision", "wrong_version", "wrong_run", "bad_score", "bad_cache",
    "processing", "failed", "pending", "missing", "count",
])
def test_stale_top_identity_never_takes_a_ranked_slot(db, published, change):
    _, run_id, identities = published
    identity = identities[-1]
    video_id = identity.video_id
    score = db.query(FaceScore).filter_by(identity_id=identity.id).one()
    rep = db.get(Face, identity.rep_face_id)
    assert videos.get_video(video_id, db=db)["final_score"] == 99.99
    if change == "quality":
        rep.quality_score = 0.7
    elif change == "base":
        score.base_score = 88
    elif change == "embedding":
        identity.mean_embedding = identities[0].mean_embedding
    elif change == "zero_embedding":
        identity.mean_embedding = bytes(512 * 4)
    elif change == "missing_rep":
        db.delete(rep)
    elif change == "wrong_rep":
        rep.identity_id = identities[0].id
    elif change == "deleted":
        db.delete(identity)
    elif change == "revision":
        score.pers_input_revision = "obsolete"
    elif change == "wrong_version":
        score.pers_model_version = "v2"
    elif change == "wrong_run":
        score.pers_run_id = run_id + 1
    elif change == "bad_score":
        score.personalized_score = float("inf")
    elif change == "bad_cache":
        db.get(VideoScore, video_id).personalized_final = float("inf")
    elif change == "count":
        identity.n_samples += 1
    else:
        db.get(Video, video_id).status = change
    db.commit()
    for sort in ("final_score", "personalized_final"):
        pages = [videos.list_videos(page=i, page_size=1, sort=sort, db=db)["items"][0]
                 for i in (1, 2, 3)]
        assert [row["final_score"] for row in pages] == [50, 0.01, None]
        assert pages[-1]["id"] == video_id
    assert videos.get_video(video_id, db=db)["personalized_final"] is None
    listing = videos.list_videos(sort="filename", db=db)
    assert next(i for i in listing["items"] if i["id"] == video_id)["final_score"] is None


@pytest.mark.parametrize("change", ["run_status", "model", "pointer", "malformed"])
def test_publication_mismatch_keeps_personal_ranking_pending(db, published, change):
    from app.db.models import ScoreRun

    _, run_id, _ = published
    run = db.get(ScoreRun, run_id)
    if change == "run_status":
        run.status = "ready"
    elif change == "model":
        run.model_version = "v2"
    elif change == "pointer":
        db.get(KVSetting, "active_score_run_id").value = "999999"
    else:
        db.get(KVSetting, "active_score_run_id").value = "{"
    db.commit()
    items = videos.list_videos(db=db)["items"]
    assert all(item["score_status"] == "pending" and item["final_score"] is None for item in items)
    assert all(item["base_final"] == 50 for item in items)


def test_stale_base_and_reset_before_failed_extraction(db, published, monkeypatch):
    from app.services import pipeline

    _, _, identities = published
    identity = identities[-1]
    video = db.get(Video, identity.video_id)
    video.identity_count = 1
    db.get(VideoScore, video.id).base_final = float("inf")
    db.commit()
    items = videos.list_videos(sort="base_final", db=db)["items"]
    assert items[-1]["id"] == video.id and items[-1]["base_final"] is None

    def fail(*args, **kwargs):
        raise RuntimeError("sampling failed")

    monkeypatch.setattr(pipeline.frame_sampler, "sample_frames", fail)
    monkeypatch.setattr(pipeline, "get_scorer", lambda: None)
    with pytest.raises(RuntimeError, match="sampling failed"):
        pipeline._process_video(db, None, video)
    db.rollback()
    assert db.get(VideoScore, video.id) is None
    assert video.identity_count == 0
    assert videos.get_video(video.id, db=db)["final_score"] is None


def test_corrupt_ready_record_cannot_republish_infinity(db, published):
    models, _, _ = published
    added = add_identity(db, 2)
    incremental_scores.score_video(db, models, added.video_id)
    record = db.query(IncrementalIdentityScore).one()
    record.score = float("inf")
    db.query(FaceScore).filter_by(identity_id=added.id).one().personalized_score = None
    db.commit()
    assert incremental_scores.score_video(db, models, added.video_id)["ready"] == 1
    assert record.score == pytest.approx(25.005)
    assert videos.get_video(added.video_id, db=db)["final_score"] == 25
