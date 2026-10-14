import time
import json
import numpy as np

from app.db.models import (ExtractionRun, Face, FaceIdentity, ShadowIdentity,
                           ShadowObservation)
from sqlalchemy import select
from app.services import shadow_extraction
from app.services import pipeline
from app.services import shadow_scores
from test_shadow_extraction import _sample
from test_shadow_extraction import _video


def test_shadow_api_starts_lists_and_never_touches_current_results(
        client, monkeypatch):
    from app.db import session as db_session_mod
    with db_session_mod.SessionLocal() as db:
        video = _video(db, 10)
        identity = FaceIdentity(video_id=video.id, n_samples=1)
        db.add(identity)
        db.flush()
        face = Face(video_id=video.id, identity_id=identity.id,
                    timestamp_sec=1.0, thumb_path="test/current.jpg")
        db.add(face)
        db.flush()
        identity.rep_face_id = face.id
        monkeypatch.setattr(shadow_extraction, "_model_manifest",
                            lambda: {"det": "a", "emb": "b", "gender": "c"})

        class Engine:
            def process_frame(self, image, **kwargs):
                return []
        monkeypatch.setattr(pipeline, "get_face_engine", lambda: Engine())
        monkeypatch.setattr(shadow_extraction, "sample_frames", lambda *a, **k: [])
        run = shadow_extraction.create_run(db, video)
        run_id = run.id
        video_id = video.id
        db.commit()

    detail = client.get(f"/api/shadow/runs/{run_id}")
    assert detail.status_code == 200
    assert detail.json()["status"] == "building"
    assert detail.json()["current_identity_count"] == 1
    assert "current_status_message" in detail.json()

    response = client.post("/api/shadow/start", json={"video_ids": [video_id]})
    assert response.status_code == 202
    job_id = response.json()["job"]["id"]
    deadline = time.time() + 10
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "failed"):
            break
        time.sleep(.02)
    assert job["status"] == "done", job
    listed = client.get("/api/shadow/runs").json()["items"]
    assert listed[0]["status"] == "ready"
    assert listed[0]["result"]["observations"] == 0
    assert "shadow_identities" in listed[0]
    assert client.get(f"/api/videos/{video_id}").json()["identity_count"] is None


def test_shadow_start_requires_current_faces(client, db):
    video = _video(db, 12)
    video_id = video.id
    response = client.post("/api/shadow/start", json={"video_ids": [video_id]})
    assert response.status_code == 409
    assert response.json()["code"] == "NO_ELIGIBLE_VIDEOS"


def test_shadow_random_start_selects_comparable_videos_and_queues_each_run(
        client, db, monkeypatch):
    first = _video(db, 20)
    second = _video(db, 21)
    for video in (first, second):
        db.add(FaceIdentity(video_id=video.id, n_samples=1))
    monkeypatch.setattr(shadow_extraction, "_model_manifest",
                        lambda: {"det": "a", "emb": "b", "gender": "c"})
    db.commit()

    response = client.post("/api/shadow/start-random", json={"count": 2})
    assert response.status_code == 202
    payload = response.json()
    assert len(payload["runs"]) == len(payload["jobs"]) == 2
    assert {run["video_id"] for run in payload["runs"]} == {first.id, second.id}
    assert all(run["status"] == "building" for run in payload["runs"])

    jobs = db.execute(select(ExtractionRun)).scalars().all()
    assert {job.legacy_video_id for job in jobs} == {first.id, second.id}


def test_shadow_score_api_runs_ready_cache(db, client, monkeypatch):
    video = _video(db, 11)
    extraction = ExtractionRun(
        source_revision_id=1, legacy_video_id=video.id, config_hash="extraction",
        config_json="{}", model_manifest="{}", status="ready")
    db.add(extraction)
    db.flush()
    observation = shadow_extraction._persist_observation(
        db, extraction, _sample(0, np.linspace(0, 1, 8, dtype=np.float32)), None)
    observation.source_asset_hash = observation.crop_hash = "asset-hash"
    observation.thumb_path = "shadow/test.jpg"
    observation.source_frame_width = 640
    observation.source_frame_height = 480
    observation.asset_x1, observation.asset_y1 = 10.0, 20.0
    observation.asset_x2, observation.asset_y2 = 50.0, 120.0
    identity = ShadowIdentity(
        run_id=extraction.id, n_samples=1, rep_observation_id=observation.id,
        member_observation_ids=json.dumps([observation.id]),
        quality_status="eligible")
    db.add(identity)
    db.commit()
    run_id, score_run_id = extraction.id, None
    monkeypatch.setattr(shadow_scores, "_model_hash", lambda: "model-hash")
    monkeypatch.setattr(shadow_scores, "_score_observation", lambda *_: (3.0, 50.0))

    response = client.post(f"/api/shadow/{run_id}/score")
    assert response.status_code == 202
    job_id = response.json()["job"]["id"]
    score_run_id = response.json()["score_run"]["id"]
    deadline = time.time() + 10
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "failed"):
            break
        time.sleep(.02)
    assert job["status"] == "done", job
    detail = client.get(f"/api/shadow/runs/{run_id}").json()
    assert detail["score_run"]["id"] == score_run_id
    assert detail["score_run"]["status"] == "ready"
    assert detail["score_run"]["model_hash"] == "model-hash"
    assert detail["score_run"]["identities"][0]["observation_count"] == 1
    assert detail["score_run"]["identities"][0]["score"] == 50.0
