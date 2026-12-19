import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (Face, FaceIdentity, FaceScore, FeedbackEvent, Job, PairComparison,
                           PreferenceExposure, PreferenceGroup, PreferenceObservation,
                           PreferenceTestUse, PreferenceUpdate, PreferenceVideoGroup, UserRating, Video)
from app.services import (feedback_events, jobs, personalizer, preference_feedback,
                          preference_partitions as partitions, preference_updates as updates,
                          scoring_inputs)


def seed_feedback(db, tmp_path, count=120):
    generation = partitions.initialize(db, tmp_path)
    generator = np.random.default_rng(922)
    for role, number in (("training", 24), ("fresh_test", count)):
        for index in range(number):
            identities, groups, stimuli = [], [], []
            for side in range(2):
                video = Video(path=f"/{role}/{index}/{side}.mp4", filename=f"{index}-{side}.mp4",
                              dir_path=f"/{role}", status="done", created_at="2099-01-01T00:00:00+00:00")
                db.add(video)
                db.flush()
                embedding = generator.normal(0, 0.03, 512).astype(np.float32)
                embedding[0] = 0.4 if side == 0 else -0.4
                embedding /= np.linalg.norm(embedding)
                identity = FaceIdentity(video_id=video.id, n_samples=1, mean_embedding=embedding.tobytes())
                db.add(identity)
                db.flush()
                face = Face(video_id=video.id, identity_id=identity.id, timestamp_sec=0,
                            bbox_x1=0, bbox_y1=0, bbox_x2=64, bbox_y2=64, det_score=1, quality_score=1)
                db.add(face)
                db.flush()
                identity.rep_face_id = face.id
                db.add(FaceScore(id=1000 + identity.id, identity_id=identity.id,
                                base_score=(50 if side == 0 else 55) if index % 2 else (40 if side == 0 else 60)))
                group = PreferenceGroup(role=role, origin="prospective", quarantined=0)
                db.add(group)
                db.flush()
                db.add(PreferenceVideoGroup(video_id=video.id, group_id=group.id))
                db.add(PreferenceObservation(identity_id=identity.id,
                    embedding_hash=hashlib.sha256(identity.mean_embedding).hexdigest(),
                    group_id=group.id, embedding=identity.mean_embedding))
                path = settings.data_dir / "thumbs" / f"{identity.id // 1000:03d}" / f"{identity.id}.jpg"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(f"synthetic-{identity.id}".encode())
                subject = feedback_events.ensure_identity_subject(db, identity.id)
                stimuli.append(feedback_events.ensure_identity_stimulus(db, subject))
                identities.append(identity)
                groups.append(group)
            exposure = PreferenceExposure(id=f"{role}-{index}", left_identity_id=identities[0].id,
                right_identity_id=identities[1].id, left_group_id=groups[0].id, right_group_id=groups[1].id,
                left_stimulus_id=stimuli[0].id, right_stimulus_id=stimuli[1].id,
                role=role, source="random", score_exposure=0, answer="prefer_left",
                response_json=json.dumps({"answer": "prefer_left"}), answered_at=generation["created_at"])
            db.add(exposure)
            pair = PairComparison(winner_identity_id=identities[0].id, loser_identity_id=identities[1].id)
            db.add(pair)
            db.flush()
            feedback_events.record_pair(db, pair, exposure=exposure)
    db.commit()


def new_update(db):
    update = PreferenceUpdate(status="queued")
    db.add(update)
    db.commit()
    return update


@pytest.fixture()
def prepared(db, tmp_path):
    seed_feedback(db, tmp_path)
    update = new_update(db)
    result = updates.run(db, tmp_path, update.id)
    assert result["status"] == "ready", result
    return update


def test_real_shared_update_gate_publishes_atomically_and_retains_feedback(db, tmp_path, prepared):
    counts = {model: db.query(model).count() for model in (FaceIdentity, Face, UserRating, PairComparison, FeedbackEvent)}
    assert scoring_inputs.active_publication(db) == (None, None)
    assert db.query(PreferenceTestUse).count() == 240
    checked = updates.require_release(db, tmp_path, prepared.candidate_version,
                                      prepared.candidate_hash, prepared.evaluation_run_id)
    assert checked.id == prepared.id
    result = personalizer.activate(db, tmp_path, prepared.candidate_version,
        evaluation_run_id=prepared.evaluation_run_id, model_hash=prepared.candidate_hash)
    db.refresh(prepared)
    assert prepared.status == "published" and prepared.published_run_id == result["score_run_id"]
    assert scoring_inputs.active_publication(db) == (prepared.candidate_version, result["score_run_id"])
    assert {model: db.query(model).count() for model in counts} == counts


def test_insufficient_fresh_data_does_not_predict_or_consume(db, tmp_path, monkeypatch):
    seed_feedback(db, tmp_path, count=2)
    monkeypatch.setattr(scoring_inputs, "predict", lambda *arguments: pytest.fail("fresh predictions are forbidden"))
    update = new_update(db)
    result = updates.run(db, tmp_path, update.id)
    assert result["status"] == "keep_current"
    assert "insufficient_overall_pairs" in result["report"]["reasons"]
    assert update.candidate_version is not None
    assert update.test_input is None and db.query(PreferenceTestUse).count() == 0


def test_no_feedback_keeps_existing_publication(db, tmp_path):
    result = updates.run(db, tmp_path, new_update(db).id)
    assert result["status"] == "keep_current"
    assert result["report"]["reasons"] == ["insufficient_training_feedback"]


@pytest.mark.parametrize("change", ["undo", "new_rating", "input", "group", "candidate", "baseline",
                                    "test_input", "test_event", "training_event"])
def test_release_revalidates_used_evidence(db, tmp_path, prepared, change):
    exposure = db.get(PreferenceExposure, "fresh_test-0")
    if change == "undo":
        preference_feedback.undo(db, exposure.id)
    elif change == "new_rating":
        rating = UserRating(identity_id=exposure.left_identity_id, rating_type="thumbs", rating_value="up")
        db.add(rating)
        db.flush()
        feedback_events.record_rating(db, rating)
    elif change == "input":
        db.scalars(select(FaceScore).where(FaceScore.identity_id == exposure.left_identity_id)).first().base_score += 1
    elif change == "group":
        db.get(PreferenceGroup, exposure.left_group_id).quarantined = 1
    elif change == "candidate":
        path = tmp_path / "personalizer" / f"{prepared.candidate_version}.npz"
        path.write_bytes(path.read_bytes() + b"changed")
    elif change == "baseline":
        from app.db.models import KVSetting
        db.add(KVSetting(key="active_score_run_id", value="999"))
    elif change == "test_input":
        payload = json.loads(prepared.test_input)
        payload["features"][0][0] += 1
        prepared.test_input = json.dumps(payload)
    else:
        prefix = "training" if change == "training_event" else "fresh_test"
        event = db.scalars(select(FeedbackEvent).where(FeedbackEvent.exposure_id == f"{prefix}-0")).first()
        event.event_value = "modified"
    db.commit()
    with pytest.raises(ValueError):
        updates.require_release(db, tmp_path, prepared.candidate_version,
                                  prepared.candidate_hash, prepared.evaluation_run_id)
    assert scoring_inputs.active_publication(db)[0] is None


def test_unrelated_new_video_does_not_invalidate_gate(db, tmp_path, prepared):
    db.add(Video(path="/unrelated.mp4", filename="unrelated.mp4", dir_path="/", status="pending"))
    db.commit()
    assert updates.require_release(db, tmp_path, prepared.candidate_version,
                                   prepared.candidate_hash, prepared.evaluation_run_id).id == prepared.id


def test_feedback_revoked_while_scores_are_building_prevents_atomic_publication(db, tmp_path, prepared, monkeypatch):
    from app.services import score_runs
    original_build = score_runs.build_score_run

    def build_then_undo(session, *arguments, **keywords):
        run = original_build(session, *arguments, **keywords)
        preference_feedback.undo(session, "fresh_test-0")
        session.commit()
        return run

    monkeypatch.setattr(score_runs, "build_score_run", build_then_undo)
    with pytest.raises(ValueError):
        personalizer.activate(db, tmp_path, prepared.candidate_version,
            evaluation_run_id=prepared.evaluation_run_id, model_hash=prepared.candidate_hash)
    assert scoring_inputs.active_publication(db) == (None, None)
    assert db.query(FaceScore).filter(FaceScore.pers_run_id.is_not(None)).count() == 0
    db.refresh(prepared)
    assert prepared.status == "ready" and prepared.published_run_id is None


@pytest.mark.parametrize("when", ["queued", "building"])
def test_worker_revalidates_model_hash_before_publication(db, tmp_path, prepared, monkeypatch, when):
    from app.services import pipeline, score_runs
    monkeypatch.setattr(settings, "models_dir", tmp_path)
    job = updates.apply(db, tmp_path, prepared.id)
    path = tmp_path / "personalizer" / f"{prepared.candidate_version}.npz"

    def change_model():
        path.write_bytes(path.read_bytes() + b"modified")

    if when == "queued":
        change_model()
    else:
        original_build = score_runs.build_score_run

        def build_then_change(*arguments, **keywords):
            result = original_build(*arguments, **keywords)
            change_model()
            return result

        monkeypatch.setattr(score_runs, "build_score_run", build_then_change)
    with pytest.raises(ValueError, match="hash|changed"):
        pipeline.activate_handler(db, job, json.loads(job.params))
    assert scoring_inputs.active_publication(db) == (None, None)
    assert all(score.personalized_score is None for score in db.query(FaceScore))


@pytest.mark.parametrize("rating_type,value", [("score", "8"), ("thumbs", "up")])
def test_replacing_a_used_training_rating_invalidates_release(db, tmp_path, rating_type, value):
    seed_feedback(db, tmp_path)
    original = db.get(PreferenceExposure, "training-0")
    exposure = PreferenceExposure(id="training-rating", left_identity_id=original.left_identity_id,
        left_group_id=original.left_group_id, left_stimulus_id=original.left_stimulus_id,
        role="training", source="random", score_exposure=0, answer="score" if rating_type == "score" else "like")
    db.add(exposure)
    rating = UserRating(identity_id=original.left_identity_id, rating_type=rating_type, rating_value=value)
    db.add(rating)
    db.flush()
    feedback_events.record_rating(db, rating, exposure=exposure)
    db.commit()
    update = new_update(db)
    assert updates.run(db, tmp_path, update.id)["status"] == "ready"
    db.add(UserRating(identity_id=rating.identity_id, rating_type=rating_type, rating_value=value))
    db.commit()
    with pytest.raises(ValueError, match="评分已被替换"):
        updates.require_release(db, tmp_path, update.candidate_version, update.candidate_hash, update.evaluation_run_id)


def test_consumed_aliases_stay_consumed_after_group_merge(db, prepared):
    used = db.scalars(select(PreferenceTestUse)).first()
    alias = db.get(PreferenceGroup, used.group_id)
    replacement = PreferenceGroup(role="fresh_test", origin="prospective", quarantined=0)
    db.add(replacement)
    db.flush()
    alias.parent_id = replacement.id
    db.commit()
    assert updates._consumed_roots(db)[replacement.id] == {prepared.id}


@pytest.mark.parametrize("missing", ["identity", "feature"])
def test_incomplete_fresh_coverage_never_consumes_test_groups(db, tmp_path, missing):
    seed_feedback(db, tmp_path)
    identifier = db.get(PreferenceExposure, "fresh_test-0").left_identity_id
    identity = db.get(FaceIdentity, identifier)
    if missing == "identity":
        db.delete(identity)
    else:
        identity.mean_embedding = None
    db.commit()
    update = new_update(db)
    result = updates.run(db, tmp_path, update.id)
    assert result["status"] == "keep_current"
    assert result["report"]["reasons"] == [f"fresh_test_missing_{missing}"]
    assert db.query(PreferenceTestUse).count() == 0


def test_consumed_candidate_cannot_try_another_cohort(db, tmp_path, prepared):
    update = new_update(db)
    result = updates.run(db, tmp_path, update.id)
    assert update.candidate_hash == prepared.candidate_hash
    assert result["status"] == "keep_current"
    assert result["report"]["reasons"] == ["candidate_already_tested"]
    assert db.query(PreferenceTestUse).count() == 240


def test_pause_after_consumption_replays_same_candidate_and_same_cohort(db, tmp_path):
    seed_feedback(db, tmp_path)
    update = new_update(db)
    checkpoints = []

    def pause():
        checkpoints.append(True)
        if len(checkpoints) == 3:
            raise jobs.JobInterrupted("paused")

    with pytest.raises(jobs.JobInterrupted):
        updates.run(db, tmp_path, update.id, checkpoint=pause)
    original = (update.candidate_hash, update.test_input, update.test_manifest)
    assert db.query(PreferenceTestUse).count() == 240
    assert update.tested_at is None
    result = updates.run(db, tmp_path, update.id)
    assert result["status"] == "ready"
    assert (update.candidate_hash, update.test_input, update.test_manifest) == original
    assert len(list((tmp_path / "personalizer").glob("*.npz"))) == 1


def test_restart_pauses_update_instead_of_discarding_frozen_work(db):
    job = Job(type="preference_update", status="running", params="{}")
    db.add(job)
    db.commit()
    assert jobs.reset_stale_jobs(db) == 1
    db.refresh(job)
    assert job.status == "paused"


def test_concurrent_submission_is_atomic_and_idempotent(db):
    engine = db.get_bind()
    db.commit()

    def submit():
        with Session(engine, expire_on_commit=False) as session:
            return updates.submit(session, "same-request").id

    with ThreadPoolExecutor(max_workers=4) as executor:
        identifiers = list(executor.map(lambda index: submit(), range(4)))
    assert len(set(identifiers)) == 1
    assert db.query(Job).count() == 1


@pytest.mark.parametrize("status", ["queued", "running", "paused"])
def test_submission_rejects_new_request_while_existing_job_is_active(db, status):
    db.add(Job(type="preference_update", status=status, params="{}"))
    db.commit()
    with pytest.raises(RuntimeError):
        updates.submit(db, "another-request")


def test_update_api_recovers_server_job_and_retries_original_request(client, db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "models_dir", tmp_path)
    first = client.post("/api/preference/updates", json={"request_id": "api-check-once"})
    assert first.status_code == 202
    update_id = first.json()["id"]
    for _ in range(100):
        latest = client.get("/api/preference/updates").json()["latest"]
        if latest["status"] == "keep_current":
            break
        time.sleep(0.02)
    assert latest["id"] == update_id and latest["status"] == "keep_current"
    repeated = client.post("/api/preference/updates", json={"request_id": "api-check-once"})
    assert repeated.status_code == 202 and repeated.json()["id"] == update_id
    assert client.get(f"/api/preference/updates/{update_id}").json()["id"] == update_id
    assert client.post(f"/api/preference/updates/{update_id}/apply").status_code == 400


@pytest.mark.parametrize("entry", ["new", "legacy"])
def test_real_ready_gate_accepts_both_api_entry_points(client, db, tmp_path, prepared, monkeypatch, entry):
    monkeypatch.setattr(settings, "models_dir", tmp_path)
    if entry == "new":
        response = client.post(f"/api/preference/updates/{prepared.id}/apply")
        repeated = client.post(f"/api/preference/updates/{prepared.id}/apply")
        assert repeated.status_code == 202
        assert repeated.json()["job"]["id"] == response.json()["job"]["id"]
    else:
        response = client.post(f"/api/train/activate/{prepared.candidate_version}",
                               json={"evaluation_run_id": prepared.evaluation_run_id})
    assert response.status_code == 202, response.text
    job = response.json()["job"]
    assert job["pool"] == "interactive"
    for _ in range(200):
        result = client.get(f"/api/jobs/{job['id']}").json()
        if result["status"] in ("done", "failed"):
            break
        time.sleep(0.05)
    assert result["status"] == "done", result
    latest = client.get(f"/api/preference/updates/{prepared.id}").json()
    assert latest["status"] == "published" and latest["published_run_id"] is not None


def test_update_uses_late_stratum_and_freezes_only_selected_roots(db, tmp_path):
    seed_feedback(db, tmp_path, count=350)
    for index in range(350):
        exposure = db.get(PreferenceExposure, f"fresh_test-{index}")
        for identifier, base in zip((exposure.left_identity_id, exposure.right_identity_id),
                                    (40, 60) if index < 300 else (50, 55)):
            db.query(FaceScore).filter_by(identity_id=identifier).one().base_score = base
    db.commit()
    update = new_update(db)
    result = updates.run(db, tmp_path, update.id)
    assert result["status"] == "ready"
    report = result["report"]
    assert report["cohort"]["pool_pairs"] == 350
    assert report["cohort"]["selected_pairs"] == 300
    assert report["structure"]["near"]["pairs"] >= 20
    assert report["structure"]["far"]["pairs"] >= 20
    frozen = json.loads(update.test_manifest)
    train = json.loads(update.training_manifest)
    used = set(db.scalars(select(PreferenceTestUse.group_id)))
    assert used == set(frozen["group_ids"])
    assert len(used) == 600 and used.isdisjoint(train["group_ids"])
    assert frozen["selection"] == report["cohort"]
    assert scoring_inputs.active_publication(db) == (None, None)


def test_missing_base_blocks_update_before_any_consumption(db, tmp_path):
    seed_feedback(db, tmp_path, count=2)
    missing = db.get(PreferenceExposure, "fresh_test-0").right_identity_id
    db.query(FaceScore).filter_by(identity_id=missing).one().base_score = None
    db.commit()
    result = updates.run(db, tmp_path, new_update(db).id)
    assert result["status"] == "keep_current"
    assert result["report"]["reasons"] == ["fresh_test_missing_base"]
    assert db.query(PreferenceTestUse).count() == 0
