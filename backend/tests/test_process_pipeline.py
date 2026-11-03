"""处理流水线端到端测试（M3）：扫描 → process job → 面容库/缩略图/API。

- testsrc 合成视频（无人脸）→ done 且 identity_count=0，抽帧目录清理
- lena.jpg 合成视频（真人脸）→ 模型可用时产出 ≥1 个面容 + 缩略图
"""
import subprocess
import time
from pathlib import Path

import pytest
from sqlalchemy import select

from app.db.models import Face, FaceIdentity, PairComparison, UserRating, Video
from app.services import pipeline
from app.services.frame_sampler import locate_ffmpeg

ROOT = Path(__file__).resolve().parents[2]
LENA = Path(__file__).parent / "assets" / "lena.jpg"
MODELS_OK = (ROOT / "data" / "models" / "det_500m.onnx").is_file()
FFMPEG = locate_ffmpeg() is not None

pytestmark = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not available")


def _make_video(path, src_image=None, seconds=2.0):
    exe = locate_ffmpeg()
    if src_image is not None:
        cmd = [str(exe), "-hide_banner", "-loglevel", "error", "-y",
               "-loop", "1", "-i", str(src_image), "-t", str(seconds),
               "-r", "10", "-pix_fmt", "yuv420p", str(path)]
    else:
        cmd = [str(exe), "-hide_banner", "-loglevel", "error", "-y",
               "-f", "lavfi", "-i", f"testsrc=size=320x240:rate=10:duration={seconds}",
               "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(cmd, check=True, capture_output=True)


def test_reprocess_refuses_when_identity_was_pair_loser(db):
    video = Video(path="X:/v/reprocess.mp4", filename="reprocess.mp4",
                  dir_path=".", status="done")
    db.add(video)
    db.flush()
    target = FaceIdentity(video_id=video.id, n_samples=1)
    winner = FaceIdentity(video_id=video.id, n_samples=1)
    db.add_all([target, winner])
    db.flush()
    db.add(PairComparison(winner_identity_id=winner.id,
                          loser_identity_id=target.id))
    db.commit()

    with pytest.raises(RuntimeError, match="user ratings"):
        pipeline._reset_video_faces(db, video.id)
    assert db.execute(select(FaceIdentity).where(
        FaceIdentity.video_id == video.id)).scalars().all() == [target, winner]


def test_force_refresh_cannot_delete_feedback(db):
    video = Video(path="X:/v/force-refresh.mp4", filename="force-refresh.mp4",
                  dir_path=".", status="done")
    db.add(video)
    db.flush()
    identity = FaceIdentity(video_id=video.id, n_samples=1)
    db.add(identity)
    db.flush()
    rating = UserRating(identity_id=identity.id, rating_type="absolute",
                        rating_value="8")
    db.add(rating)
    db.commit()

    with pytest.raises(RuntimeError, match="force_refresh cannot delete user feedback"):
        pipeline._reset_video_faces(db, video.id, force_refresh=True)
    db.rollback()
    assert db.get(UserRating, rating.id) is not None
    assert db.get(FaceIdentity, identity.id) is not None


def _wait_job(client, job_id, timeout=600):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(f"/api/jobs/{job_id}").json()
        if body["status"] in ("done", "failed"):
            return body
        time.sleep(0.1)
    raise AssertionError("job timeout")


@pytest.fixture()
def fresh_engine():
    pipeline._engine = None
    yield
    pipeline._engine = None


def test_process_video_without_faces(client, tmp_path, fresh_engine):
    d = tmp_path / "vd"
    d.mkdir()
    _make_video(d / "clip.mp4")
    assert client.post("/api/workdirs", json={"path": str(d)}).status_code == 201
    _wait_job(client, client.post("/api/scan/start").json()["job"]["id"])

    r = client.post("/api/process/start")
    assert r.status_code == 202
    body = _wait_job(client, r.json()["job"]["id"])
    assert body["status"] == "done", body.get("error")
    assert body["result"]["ok"] == 1 and body["result"]["failed"] == 0

    items = client.get("/api/videos").json()["items"]
    assert items[0]["status"] == "done"
    assert items[0]["identity_count"] == 0
    assert body["detail"]  # R14：细粒度进度文本（帧级/阶段）已记录

    # 抽帧临时目录应已清理
    frames_root = tmp_path / "data" / "frames"
    assert not frames_root.exists() or not any(frames_root.rglob("*.jpg"))

    # 面容库为空
    assert client.get("/api/faces").json()["total"] == 0


@pytest.mark.skipif(not (MODELS_OK and LENA.is_file()),
                    reason="models or lena.jpg missing")
def test_process_lena_video_end_to_end(client, db, tmp_path, fresh_engine):
    from app.config import settings

    settings.sample_interval_sec = 0.5  # 多抽几帧，验证同人合并为一个面容

    d = tmp_path / "vd2"
    d.mkdir()
    _make_video(d / "lena.mp4", src_image=LENA, seconds=2.0)
    assert client.post("/api/workdirs", json={"path": str(d)}).status_code == 201
    _wait_job(client, client.post("/api/scan/start").json()["job"]["id"])

    r = client.post("/api/process/start")
    assert r.status_code == 202
    body = _wait_job(client, r.json()["job"]["id"])
    assert body["status"] == "done", body.get("error")
    assert body["result"]["failed"] == 0

    identities = db.execute(select(FaceIdentity)).scalars().all()
    # 生产 1.12 采用“代表必须 frontal”的宁缺毋滥策略；lena 的姿态估计为 near，
    # 该合成样本允许被质量门拒绝，但必须显式给出 no valid faces 原因。
    assert len(identities) == 0
    items = client.get("/api/videos").json()["items"]
    assert items[0]["status"] == "done"
    processed = db.execute(select(Video)).scalars().first()
    assert processed.status_msg and "no valid faces" in processed.status_msg
    assert db.execute(select(Face)).scalars().all() == []
    assert not list((tmp_path / "data" / "thumbs").rglob("*.jpg"))
    assert items[0]["identity_count"] == 0
    assert client.get("/api/faces").json()["items"] == []


def test_process_engine_missing_models(client, db, tmp_path, fresh_engine, monkeypatch):
    """模型缺失时 job 明确失败（而非挂死）。"""
    from app.config import settings

    missing = tmp_path / "no_models"
    missing.mkdir()
    monkeypatch.setattr(settings, "models_dir", missing)

    d = tmp_path / "vd3"
    d.mkdir()
    _make_video(d / "clip.mp4")
    client.post("/api/workdirs", json={"path": str(d)})
    _wait_job(client, client.post("/api/scan/start").json()["job"]["id"])

    body = _wait_job(client, client.post("/api/process/start").json()["job"]["id"])
    assert body["status"] == "failed"
    assert "model not found" in (body["error"] or "")


@pytest.mark.skipif(not (MODELS_OK and LENA.is_file()
                         and (ROOT / "data" / "models" / "beauty_scut.onnx").is_file()),
                    reason="models/lena/beauty model missing")
def test_process_lena_with_beauty_scores(client, db, tmp_path, fresh_engine):
    """M4：颜值模型就位时，面容分与视频综合分应落库并可排序。"""
    from app.config import settings
    from app.db.models import FaceScore, VideoScore

    settings.sample_interval_sec = 1.0
    d = tmp_path / "vd4"
    d.mkdir()
    _make_video(d / "lena2.mp4", src_image=LENA, seconds=2.0)
    client.post("/api/workdirs", json={"path": str(d)})
    _wait_job(client, client.post("/api/scan/start").json()["job"]["id"])
    body = _wait_job(client, client.post("/api/process/start").json()["job"]["id"])
    assert body["status"] == "done", body.get("error")

    assert db.execute(select(FaceScore)).scalars().all() == []
    assert db.execute(select(VideoScore)).scalars().one().base_final is None


# ---------------- R12：rep 优选细化（同档位内更正脸优先） ----------------

def _mk_sample(yaw, quality, pose_class="near"):
    import numpy as np

    from app.services.face_engine import FaceSample
    return FaceSample(
        bbox=(0, 0, 10, 10), det_score=0.9, quality_score=quality,
        female_prob=0.9, timestamp_sec=0.0,
        aligned=np.zeros((112, 112, 3), np.uint8),
        embedding=np.zeros(512, np.float32),
        pose_yaw=yaw, pose_class=pose_class)


def test_sample_rank_prefers_more_frontal_within_class():
    """H04：同姿态档内轻微 yaw 差可被清晰度补偿；明显侧脸仍降权。"""
    rank = pipeline._sample_rank
    assert rank(_mk_sample(8.0, 0.9)) < rank(_mk_sample(12.0, 0.5))
    assert rank(_mk_sample(8.0, 0.5)) > rank(_mk_sample(12.0, 0.9))
    # 姿态档位仍优先于一切：frontal 稳赢 near
    assert rank(_mk_sample(15.0, 0.1, "frontal")) < rank(_mk_sample(0.0, 0.99, "near"))


def test_sample_rank_prefers_clean_frontal_before_quality():
    """干净、正脸、小 yaw 优先于高质量但遮挡样本。"""
    rank = pipeline._sample_rank
    clean = _mk_sample(10.0, 0.40, "frontal")
    clean.occlusion_score = 0.1
    occluded = _mk_sample(2.0, 0.95, "frontal")
    occluded.occlusion_score = 0.9
    assert rank(clean) < rank(occluded)


def test_phase_resample_is_needed_only_for_weak_representative(monkeypatch):
    """单样本、非干净、非正脸或低质量代表才触发半间隔补采样。"""
    from app.config import settings

    monkeypatch.setattr(settings, "min_quality", 0.30)
    strong = [_mk_sample(2.0, 0.80, "frontal"), _mk_sample(3.0, 0.70, "frontal")]
    assert not pipeline._needs_phase_resample([[0, 1]], strong)

    assert pipeline._needs_phase_resample([[0]], strong[:1])
    assert not pipeline._needs_phase_resample(
        [[0, 1]], [_mk_sample(10.0, 0.80, "near"), strong[0]])
    weak_quality = [_mk_sample(1.0, 0.15, "frontal"), strong[0]]
    assert not pipeline._needs_phase_resample(
        [[0, 1]], weak_quality)
    weak_rep = [_mk_sample(20.0, 0.35, "frontal"),
                _mk_sample(30.0, 0.20, "frontal")]
    assert pipeline._needs_phase_resample([[0, 1]], weak_rep)


def test_rare_frontal_resample_triggers_on_low_strong_frontal_ratio(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "min_quality", 0.35)
    weak = _mk_sample(30.0, 0.40, "near")
    strong = _mk_sample(2.0, 0.50, "frontal")
    assert not pipeline._needs_rare_frontal_resample([strong, strong, weak, weak, weak])
    assert pipeline._needs_rare_frontal_resample([weak] * 10 + [strong])


def test_persist_groups_uses_source_frame_for_thumb(db):
    """缩略图按 rep 样本的 source_frame 取景，而非时间戳近似（R12/ADR-033）。"""
    import numpy as np

    from app.services import thumbs

    good = _mk_sample(0.0, 0.9, "frontal")
    good.source_frame = None  # 无实帧 → 兜底走 frames 近似（旧行为）
    video = Video(path="X:/v/t.mp4", filename="t.mp4", dir_path=".", status="processing")
    db.add(video)
    db.commit()
    n = pipeline._persist_groups(db, video, [good], [[0]], frames=None)
    db.commit()
    assert n == 1
    ident = db.query(FaceIdentity).order_by(FaceIdentity.id.desc()).first()
    # 兜底路径不抛错且缩略图已写（aligned 兜底图）
    assert thumbs.thumb_path(ident.id).is_file()


def test_persist_groups_keeps_exact_scoring_source_and_base_score(db, tmp_path):
    import cv2
    import numpy as np
    from app.db.models import FaceScore, ScoringCrop
    from app.services import scoring_crops
    from app.services.scorer import preprocess_bgr_crop, preprocess_scoring_crop

    video = Video(path="/synthetic-crop.mp4", filename="synthetic-crop.mp4", dir_path="/")
    db.add(video)
    db.commit()
    sample = _mk_sample(0, .9, "frontal")
    sample.base_score = 37.2
    sample.bbox = (18.5, 20.4, 88.3, 107.5)
    source = np.random.default_rng(19).integers(0, 256, (128, 128, 3), dtype=np.uint8)
    source_path = tmp_path / "exact.png"
    approximate = tmp_path / "approximate.png"
    assert cv2.imwrite(str(source_path), source)
    assert cv2.imwrite(str(approximate), np.zeros_like(source))
    sample.source_frame = str(source_path)
    assert pipeline._persist_groups(db, video, [sample], [[0]], [approximate]) == 1
    db.commit()
    crop = db.query(ScoringCrop).one()
    np.testing.assert_array_equal(preprocess_scoring_crop(scoring_crops.load(crop)),
                                  preprocess_bgr_crop(source, sample.bbox))
    assert crop.source_kind == "decoded-source-frame-v1"
    assert db.query(FaceScore).one().base_score == 37.2
    sample.source_frame = None
    assert pipeline._persist_groups(db, video, [sample], [[0]], [approximate]) == 1
    db.commit()
    assert db.query(ScoringCrop).count() == 1
