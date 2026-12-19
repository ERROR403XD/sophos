import json

import numpy as np
import pytest
from sqlalchemy import select

from app.db.models import (ExtractionRun, MediaSource,
                           ShadowIdentity, ShadowObservation, SourceRevision, Video)
from app.services import shadow_extraction
from app.services.face_engine import FaceSample


def _video(db, number=1):
    video = Video(path=f"/x/shadow-{number}.mp4", filename=f"shadow-{number}.mp4",
                  dir_path="/x", status="done", size_bytes=100, mtime=1.0,
                  duration_sec=8.0, width=640, height=480)
    db.add(video)
    db.flush()
    source = MediaSource(source_type="video", legacy_video_id=video.id,
                         location=video.path, available=1)
    db.add(source)
    db.flush()
    revision = SourceRevision(media_source_id=source.id, fingerprint=f"legacy:{number}",
                              technical_json="{}", is_current=1)
    db.add(revision)
    db.commit()
    return video


def _sample(index, embedding):
    return FaceSample(
        det_score=.9, female_prob=.9, timestamp_sec=float(index * 2),
        aligned=np.zeros((112, 112, 3), dtype=np.uint8),
        embedding=embedding, pose_class="frontal", pose_yaw=1.0,
        quality_score=.9, bbox=(10, 10, 100, 100))


def test_create_run_is_immutable_and_config_hash_stable(db, monkeypatch):
    video = _video(db)
    monkeypatch.setattr(shadow_extraction, "_model_manifest",
                        lambda: {"det": "a", "emb": "b", "gender": "c"})
    first = shadow_extraction.create_run(db, video)
    second = shadow_extraction.create_run(db, video)
    assert first.id == second.id and first.status == "building"
    ready = first
    ready.status = "ready"
    db.commit()
    db.expire_all()
    third = shadow_extraction.create_run(db, video)
    assert third.id != first.id
    assert json.loads(first.config_json)["sample_interval_sec"] > 0
    assert len(first.config_hash) == 64


def test_persist_observation_writes_protected_shadow_asset(db, tmp_path):
    video = _video(db, 2)
    run = shadow_extraction.create_run(db, video)
    sample = _sample(0, np.linspace(0, 1, 8, dtype=np.float32))
    observation = shadow_extraction._persist_observation(db, run, sample, tmp_path)
    assert observation.crop_hash is None
    assert db.execute(select(ShadowObservation)).scalar_one().run_id == run.id


def test_persist_observation_records_scut_source_geometry(db, tmp_path):
    import cv2

    video = _video(db, 20)
    run = shadow_extraction.create_run(db, video)
    frame_path = tmp_path / "frame.jpg"
    cv2.imwrite(str(frame_path), np.zeros((480, 640, 3), dtype=np.uint8))
    sample = _sample(0, np.linspace(0, 1, 8, dtype=np.float32))
    sample.source_frame = str(frame_path)
    observation = shadow_extraction._persist_observation(db, run, sample, tmp_path)
    assert observation.source_frame_width == 640
    assert observation.source_frame_height == 480
    assert observation.asset_x1 is not None
    assert observation.asset_y1 is not None
    assert observation.asset_x2 > observation.asset_x1
    assert observation.asset_y2 > observation.asset_y1
    assert observation.thumb_path and observation.source_asset_hash


def test_execute_run_is_reproducible_without_current_results(db, monkeypatch, tmp_path):
    video = _video(db, 3)
    run = shadow_extraction.create_run(db, video)

    class Engine:
        def process_frame(self, image, **kwargs):
            return [_sample(int(kwargs["timestamp_sec"] / 2),
                            np.linspace(0, 1, 8, dtype=np.float32))]

    class Job:
        id = 1

    monkeypatch.setattr(shadow_extraction, "_model_manifest",
                        lambda: {"det": "a", "emb": "b", "gender": "c"})
    monkeypatch.setattr(shadow_extraction, "sample_frames", lambda *a, **k: [])
    monkeypatch.setattr(shadow_extraction, "_needs_phase_resample", lambda *a: False)
    result = shadow_extraction.execute_run(db, run, Engine(), Job(), tmp_path)
    assert result == {"observations": 0, "identities": 0,
                      "phase_samples": 0, "gender_rejected_groups": 0,
                      "review_rejected_groups": 0,
                      "rescued_groups": 0}
    assert run.status == "ready"
    assert db.execute(select(ShadowObservation)).scalars().all() == []
    assert db.execute(select(ShadowIdentity)).scalars().all() == []


def test_execute_run_timestamps_use_frame_index_not_sample_count(
        db, monkeypatch, tmp_path):
    import cv2
    from app.config import settings

    settings.sample_interval_sec = 2.0
    video = _video(db, 21)
    run = shadow_extraction.create_run(db, video)
    timestamps = []
    for name in ("f1.jpg", "f2.jpg", "f3.jpg"):
        cv2.imwrite(str(tmp_path / name), np.zeros((16, 16, 3), dtype=np.uint8))

    class Engine:
        def process_frame(self, image, **kwargs):
            if kwargs["timestamp_sec"] > 0:
                timestamps.append(kwargs["timestamp_sec"])
                return [_sample(int(kwargs["timestamp_sec"]),
                                np.linspace(0, 1, 8, dtype=np.float32))]
            return []

    class Job:
        id = 1

    monkeypatch.setattr(shadow_extraction, "_model_manifest",
                        lambda: {"det": "a", "emb": "b", "gender": "c"})
    monkeypatch.setattr(
        shadow_extraction, "sample_frames",
        lambda *_a, **_k: [tmp_path / "f1.jpg", tmp_path / "f2.jpg",
                           tmp_path / "f3.jpg"])
    monkeypatch.setattr(shadow_extraction, "_needs_phase_resample", lambda *_: False)
    shadow_extraction.execute_run(db, run, Engine(), Job(), tmp_path)
    assert timestamps == [2.0, 4.0]


def test_relaxed_rescue_keeps_only_best_detected_face(monkeypatch):
    from pathlib import Path
    import cv2

    class Detection:
        def __init__(self, score, quality):
            self.bbox = (10, 10, 110, 110)
            self.det_score = score
            self.kps = np.array([[40, 40], [60, 40], [50, 60], [35, 75], [65, 75]],
                                dtype=np.float32)

    class Engine:
        clip_ready = False

        def detect(self, image, det_thresh):
            assert det_thresh < 0.5
            return [Detection(0.4, 0.1), Detection(0.8, 0.2)]

        def female_prob(self, aligned):
            return 0.8

        def embed(self, aligned):
            return np.linspace(0, 1, 8, dtype=np.float32)

    class Image:
        shape = (240, 320, 3)

    def fake_align(image, kps):
        return image

    monkeypatch.setattr(cv2, "imdecode", lambda *_: Image())
    monkeypatch.setattr(shadow_extraction.np, "fromfile", lambda *_, **__: b"")
    monkeypatch.setattr(shadow_extraction, "align_face", fake_align)
    monkeypatch.setattr(shadow_extraction, "quality_score", lambda *_: 0.8)

    result = shadow_extraction._relaxed_samples([Path("/frame.jpg")], Engine())
    assert len(result) == 1
    assert result[0].det_score == 0.8


@pytest.mark.parametrize("selection,prob", [("male", 0.45), ("female", 0.55)])
def test_execute_run_rescues_gender_rejected_cluster(db, monkeypatch, tmp_path, selection, prob):
    import cv2
    from app.services import runtime_settings

    video = _video(db, 22)
    runtime_settings.set_values(db, {"gender_selection": selection})
    run = shadow_extraction.create_run(db, video)
    assert json.loads(run.config_json)["gender_selection"] == selection
    runtime_settings.set_values(db, {"gender_selection": "all"})
    embedding = np.linspace(0, 1, 8, dtype=np.float32)
    frame_path = tmp_path / "frame.jpg"
    cv2.imwrite(str(frame_path), np.zeros((480, 640, 3), dtype=np.uint8))

    class Engine:
        def process_frame(self, image, **kwargs):
            sample = _sample(0, embedding)
            sample.female_prob = prob
            sample.pose_class = "frontal"
            sample.pose_yaw = 1.0
            sample.quality_score = 0.9
            sample.occlusion_score = 0.1
            return [sample]

    class Job:
        id = 1

    monkeypatch.setattr(shadow_extraction, "_model_manifest",
                        lambda: {"det": "a", "emb": "b", "gender": "c"})
    monkeypatch.setattr(
        shadow_extraction, "sample_frames",
        lambda *a, **k: [frame_path] if a[0] == video.path else [])
    monkeypatch.setattr(
        shadow_extraction, "_collect_phase_samples",
        lambda *a, **k: timestamps.extend((0.5, 0.25, 0.75)) or 3)
    monkeypatch.setattr(shadow_extraction, "_needs_phase_resample", lambda *a: False)
    result = shadow_extraction.execute_run(db, run, Engine(), Job(), tmp_path)
    assert result["gender_rejected_groups"] == 1, result
    assert result["rescued_groups"] == 1
    assert result["identities"] == 1
    identity = db.execute(select(ShadowIdentity)).scalars().one()
    assert identity.quality_status == "eligible"


def test_execute_run_collects_rare_frontal_phases(db, monkeypatch, tmp_path):
    import cv2

    video = _video(db, 23)
    run = shadow_extraction.create_run(db, video)
    frame_path = tmp_path / "frame.jpg"
    cv2.imwrite(str(frame_path), np.zeros((480, 640, 3), dtype=np.uint8))
    timestamps = []

    class Engine:
        def process_frame(self, image, **kwargs):
            timestamps.append(kwargs["timestamp_sec"])
            sample = _sample(0, np.linspace(0, 1, 8, dtype=np.float32))
            sample.quality_score = 0.9
            sample.pose_class = "near"
            sample.pose_yaw = 30.0
            return [sample]

    class Job:
        id = 1

    monkeypatch.setattr(shadow_extraction, "_model_manifest",
                        lambda: {"det": "a", "emb": "b", "gender": "c"})
    monkeypatch.setattr(
        shadow_extraction, "sample_frames",
        lambda *a, **k: [frame_path] if a[0] == video.path else [])
    monkeypatch.setattr(
        shadow_extraction, "_collect_phase_samples",
        lambda *a, **k: timestamps.extend((0.5, 0.25, 0.75)) or 3)
    monkeypatch.setattr(shadow_extraction, "_needs_phase_resample",
                        lambda *a: False)
    result = shadow_extraction.execute_run(db, run, Engine(), Job(), tmp_path)
    assert result["phase_samples"] == 3, result
    assert 0.5 in timestamps
    assert 0.25 in timestamps and 0.75 in timestamps


def test_dedupe_phase_samples_keeps_first_exact_duplicate():
    first = _sample(0, np.linspace(0, 1, 8, dtype=np.float32))
    second = _sample(1, np.linspace(0, 1, 8, dtype=np.float32))
    third = _sample(2, np.linspace(0, 1, 8, dtype=np.float32) * 0.5)
    first.source_frame = "/frames/phase-500/f000001.jpg"
    second.source_frame = first.source_frame
    samples = [first, second, third]
    shadow_extraction._dedupe_phase_samples(samples, 0)
    assert len(samples) == 2
    assert samples[0] is first
    assert samples[1] is third


def test_execute_run_skips_phase_resampling_for_large_group_sets(db, monkeypatch, tmp_path):
    import cv2

    video = _video(db, 24)
    run = shadow_extraction.create_run(db, video)
    frame_path = tmp_path / "frame.jpg"
    cv2.imwrite(str(frame_path), np.zeros((480, 640, 3), dtype=np.uint8))

    class Engine:
        def process_frame(self, image, **kwargs):
            embedding = np.zeros(8, dtype=np.float32)
            embedding[int(kwargs["timestamp_sec"]) % 8] = 1.0
            return [_sample(int(kwargs["timestamp_sec"]), embedding)]

    class Job:
        id = 1

    monkeypatch.setattr(shadow_extraction, "_model_manifest",
                        lambda: {"det": "a", "emb": "b", "gender": "c"})
    monkeypatch.setattr(
        shadow_extraction, "sample_frames",
        lambda *a, **k: [frame_path] * 6 if a[0] == video.path else [])
    monkeypatch.setattr(shadow_extraction, "_collect_phase_samples",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError(
                            "large group sets must skip phase resampling")))
    result = shadow_extraction.execute_run(db, run, Engine(), Job(), tmp_path)
    assert result["phase_samples"] == 0


def test_execute_run_requires_frontal_shadow_representative(db, monkeypatch, tmp_path):
    import cv2

    video = _video(db, 25)
    run = shadow_extraction.create_run(db, video)
    frame_path = tmp_path / "frame.jpg"
    cv2.imwrite(str(frame_path), np.zeros((480, 640, 3), dtype=np.uint8))

    class Engine:
        def process_frame(self, image, **kwargs):
            sample = _sample(0, np.linspace(0, 1, 8, dtype=np.float32))
            sample.pose_class = "near"
            sample.pose_yaw = 30.0
            return [sample]

    class Job:
        id = 1

    monkeypatch.setattr(shadow_extraction, "_model_manifest",
                        lambda: {"det": "a", "emb": "b", "gender": "c"})
    monkeypatch.setattr(
        shadow_extraction, "sample_frames",
        lambda *a, **k: [frame_path] if a[0] == video.path else [])
    result = shadow_extraction.execute_run(db, run, Engine(), Job(), tmp_path)
    assert result["identities"] == 0
    assert result["review_rejected_groups"] == 1
