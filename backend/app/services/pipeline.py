"""任务处理器注册表（M2 起；M3 补齐 process 全流水线）。

- scan：调用 scanner.scan_all（M2）
- process：抽帧 → 人脸检测/性别/特征 → 视频内聚类 → 面容库 + 缩略图（M3）
- train：M6 实现（personalizer）
"""
from __future__ import annotations

import json
import logging
import shutil
import traceback
from pathlib import Path

import cv2
import numpy as np
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import Face, FaceIdentity, FaceScore, Job, PairComparison, UserRating, Video
from app.services import frame_sampler
from app.services import aggregator
from app.services.face_engine import FaceEngine
from app.services.jobs import register_handler
from app.services.kv import get_work_dirs
from app.services.clustering import cluster_embeddings
from app.services.scorer import BaseScorer
from app.services.scanner import scan_all

log = logging.getLogger("sophos.pipeline")

_engine: FaceEngine | None = None
_scorer: BaseScorer | None | str = None  # None=未初始化, "missing"=模型缺失（只警告一次）


def get_face_engine() -> FaceEngine:
    """进程内单例；模型缺失时抛 FileNotFoundError（job 会记为 failed）。"""
    global _engine
    if _engine is None:
        _engine = FaceEngine(
            models_dir=settings.final_models_dir(),
            det_name=settings.model_det,
            emb_name=settings.model_emb,
            gender_name=settings.model_gender,
        )
    return _engine


def get_scorer() -> BaseScorer | None:
    """颜值打分器单例；beauty_scut.onnx 缺失时返回 None（跳过打分，不阻塞流水线）。"""
    global _scorer
    if _scorer is None:
        path = settings.final_models_dir() / "beauty_scut.onnx"
        if path.is_file():
            _scorer = BaseScorer(path)
        else:
            log.warning("beauty model missing (%s); scoring skipped "
                        "(run scripts/convert_beauty_model.py)", path)
            _scorer = "missing"
    return None if _scorer == "missing" else _scorer


def _set_progress(session: Session, job: Job, done: int, total: int) -> None:
    job.done = done
    job.total = total
    session.commit()


def scan_handler(session: Session, job: Job, params: dict) -> None:
    dirs = params.get("work_dirs") or get_work_dirs(session)
    job.total = max(1, len(dirs))
    session.commit()
    report = scan_all(dirs, session,
                      progress_cb=lambda d, t: _set_progress(session, job, d, t))
    job.result = json.dumps(report.as_dict(), ensure_ascii=False)
    job.done = job.total


# ---------------- process 流水线（M3） ----------------

def _reset_video_faces(session: Session, video_id: int) -> None:
    """幂等：重处理前删除该视频的派生数据；存在用户评分则拒绝（保护用户数据）。"""
    identity_ids = session.execute(
        select(FaceIdentity.id).where(FaceIdentity.video_id == video_id)
    ).scalars().all()
    if identity_ids:
        rated = session.execute(
            select(UserRating.id).where(UserRating.identity_id.in_(identity_ids)).limit(1)
        ).scalar_one_or_none()
        compared = session.execute(
            select(PairComparison.id).where(
                PairComparison.winner_identity_id.in_(identity_ids)).limit(1)
        ).scalar_one_or_none()
        if rated is not None or compared is not None:
            raise RuntimeError("video has user ratings; refusing auto-reprocess "
                               "(manual reset required)")
        session.execute(delete(FaceScore).where(FaceScore.identity_id.in_(identity_ids)))
        session.execute(delete(PairComparison).where(
            PairComparison.winner_identity_id.in_(identity_ids)))
        session.execute(delete(PairComparison).where(
            PairComparison.loser_identity_id.in_(identity_ids)))
        session.execute(delete(UserRating).where(UserRating.identity_id.in_(identity_ids)))
    session.execute(delete(Face).where(Face.video_id == video_id))
    session.execute(delete(FaceIdentity).where(FaceIdentity.video_id == video_id))
    session.commit()


def _pick_frames_dir(video_id: int) -> Path:
    return Path(settings.data_dir) / "frames" / str(video_id)


def _process_video(session: Session, engine: FaceEngine, video: Video) -> dict:
    _reset_video_faces(session, video.id)
    video.status = "processing"
    video.status_msg = None
    session.commit()

    frames_dir = _pick_frames_dir(video.id)
    scorer = get_scorer()
    try:
        frames = frame_sampler.sample_frames(
            video.path, frames_dir, interval_sec=settings.sample_interval_sec,
            ffmpeg_exe=settings.ffmpeg_exe)
        samples = []
        for i, frame_path in enumerate(frames):
            # 等间隔抽帧的第 i 帧近似时间点 = i × interval
            # cv2.imread 对 Windows 非 ASCII 路径不可靠，用 imdecode
            data = np.fromfile(str(frame_path), dtype=np.uint8)
            img = cv2.imdecode(data, cv2.IMREAD_COLOR)
            if img is None:
                continue
            frame_samples = engine.process_frame(
                img, timestamp_sec=i * settings.sample_interval_sec,
                det_thresh=settings.det_threshold,
                min_face=settings.min_face_size,
                female_threshold=settings.female_threshold)
            if scorer is not None:
                for s in frame_samples:
                    try:
                        s.base_score = scorer.score(img, s.bbox)
                    except ValueError:
                        pass  # 裁剪过小
            samples.extend(frame_samples)
    finally:
        frame_sampler.cleanup_frames(frames_dir)

    n_identities = 0
    if samples:
        groups = cluster_embeddings(
            np.stack([s.embedding for s in samples]),
            threshold=settings.cluster_threshold)
        thumbs_dir = Path(settings.data_dir) / "thumbs"
        thumbs_dir.mkdir(parents=True, exist_ok=True)
        for group in groups:
            identity = FaceIdentity(video_id=video.id, n_samples=len(group))
            session.add(identity)
            session.flush()
            group_embs = []
            rep_sample, rep_face_id = None, None
            for idx in group:
                s = samples[idx]
                face = Face(video_id=video.id, identity_id=identity.id,
                            timestamp_sec=s.timestamp_sec,
                            bbox_x1=s.bbox[0], bbox_y1=s.bbox[1],
                            bbox_x2=s.bbox[2], bbox_y2=s.bbox[3],
                            det_score=s.det_score, quality_score=s.quality_score,
                            female_prob=s.female_prob, embedding=s.embedding.tobytes())
                session.add(face)
                session.flush()
                group_embs.append(s.embedding)
                if rep_sample is None or s.quality_score > rep_sample.quality_score:
                    rep_sample, rep_face_id = s, face.id
            identity.rep_face_id = rep_face_id
            identity.mean_embedding = np.mean(group_embs, axis=0).astype(np.float32).tobytes()
            thumb = thumbs_dir / f"{identity.id}.jpg"
            ok, buf = cv2.imencode(".jpg", rep_sample.aligned)
            if ok:
                buf.tofile(str(thumb))  # Unicode 安全写入
            if rep_sample.base_score is not None:
                session.add(FaceScore(identity_id=identity.id,
                                      base_score=rep_sample.base_score,
                                      base_model_version=scorer.version if scorer else None))
            session.flush()
            n_identities += 1

    video.status = "done"
    video.identity_count = n_identities
    if n_identities == 0:
        video.status_msg = "no female faces found"
    session.commit()
    aggregator.recompute_video(session, video.id)  # 滚动更新视频-分数对照表
    return {"identities": n_identities, "samples": len(samples)}


def process_handler(session: Session, job: Job, params: dict) -> None:
    engine = get_face_engine()  # 模型缺失 → 异常 → job failed（信息明确）
    if params.get("video_ids"):
        video_ids = [int(v) for v in params["video_ids"]]
        videos = [session.get(Video, v) for v in video_ids]
        videos = [v for v in videos if v is not None]
    else:
        videos = session.execute(
            select(Video).where(Video.status == "pending").order_by(Video.id)
        ).scalars().all()

    job.total = len(videos)
    job.done = 0
    session.commit()

    ok, failed = 0, 0
    per_video: dict[str, dict] = {}
    for i, video in enumerate(videos, start=1):
        try:
            info = _process_video(session, engine, video)
            ok += 1
            per_video[str(video.id)] = info
        except Exception as exc:  # noqa: BLE001 —— 单视频失败不阻塞整批
            log.exception("process video %s failed", video.id)
            session.rollback()
            video = session.get(Video, video.id)
            video.status = "failed"
            video.status_msg = f"{type(exc).__name__}: {exc}"
            session.commit()
            failed += 1
            per_video[str(video.id)] = {"error": str(exc)}
        job.done = i
        session.commit()

    job.result = json.dumps({"ok": ok, "failed": failed, "videos": per_video},
                            ensure_ascii=False)


def train_handler(session: Session, job: Job, params: dict) -> None:
    from app.services import personalizer

    meta = personalizer.train(session, settings.final_models_dir())
    job.result = json.dumps(meta, ensure_ascii=False)


def register_all() -> None:
    register_handler("scan", scan_handler)
    register_handler("process", process_handler)
    register_handler("train", train_handler)
