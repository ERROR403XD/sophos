"""S2 shadow generation：只追加、不替代现行提取结果。"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import asdict
from pathlib import Path

import cv2
import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (ExtractionRun, MediaSource, ShadowIdentity,
                           ShadowObservation, SourceRevision, Video)
from app.services import runtime_settings, thumbs
from app.services.face_engine import (FaceSample, align_face, is_truncated,
                                      kps_outside, occlusion_score, quality_score)
from app.services.face_engine import portrait_crop, square_crop
from app.services.frame_sampler import sample_frames
from app.services.jobs import Job, check_point
from app.services.pipeline import (_collect_phase_samples, _gender_filter_detailed,
                                   _needs_phase_resample,
                                   _needs_rare_frontal_resample, _rescue_group,
                                   _sample_rank)
from app.services.clustering import cap_groups, cluster_embeddings, frame_constraints, merge_groups

log = logging.getLogger("sophos.shadow_extraction")
AGGREGATION_VERSION = "s2-shadow-v5"


def _dedupe_phase_samples(samples: list[FaceSample], start: int) -> None:
    seen: set[tuple[str | None, bytes]] = set()
    duplicate_indexes: set[int] = set()
    for index in range(start, len(samples)):
        sample = samples[index]
        key = (sample.source_frame, sample.embedding.tobytes())
        if key in seen:
            duplicate_indexes.add(index)
        else:
            seen.add(key)
    for index in sorted(duplicate_indexes, reverse=True):
        samples.pop(index)




def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _config(session: Session) -> dict:
    keys = (
        "sample_interval_sec", "phase_resample_enabled", "phase_resample_max_frames",
        "det_threshold", "min_face_size", "min_quality", "max_yaw_deg",
        "max_pitch_deg", "clip_profile_max", "cluster_threshold",
        "merge_threshold", "merge_review_threshold",
        "merge_cooccur_tolerance_sec", "merge_singleton_threshold",
        "clip_enabled", "female_identity_threshold", "clip_gender_min",
        "max_faces_per_person", "cap_merge_floor", "require_frontal_rep",
        "rare_frontal_ratio", "model_det", "model_emb", "model_gender",
    )
    config = {key: getattr(settings, key) for key in keys}
    config["gender_selection"] = runtime_settings.get_value(session, "gender_selection")
    return config


def _model_manifest() -> dict:
    root = settings.final_models_dir()
    names = (settings.model_det, settings.model_emb, settings.model_gender)
    result = {}
    for name in names:
        path = root / name
        result[name] = (hashlib.sha256(path.read_bytes()).hexdigest()
                        if path.is_file() else None)
    return result


def _current_revision(session: Session, video: Video) -> SourceRevision:
    from app.services.source_revisions import ensure_video_revision
    return ensure_video_revision(session, video)


def _remove_shadow_rows(session: Session, run_id: int, thumbs_root: Path) -> None:
    observations = session.execute(select(ShadowObservation).where(
        ShadowObservation.run_id == run_id)).scalars().all()
    for observation in observations:
        if observation.thumb_path:
            try:
                (thumbs_root / observation.thumb_path).unlink(missing_ok=True)
            except OSError:
                log.warning("shadow thumb cleanup failed: run=%s", run_id)
    for identity in session.execute(select(ShadowIdentity).where(
            ShadowIdentity.run_id == run_id)).scalars():
        session.delete(identity)
    for observation in observations:
        session.delete(observation)
    session.flush()


def create_run(session: Session, video: Video) -> ExtractionRun:
    revision = _current_revision(session, video)
    config = _config(session)
    models = _model_manifest()
    config_hash = hashlib.sha256(_json({
        "config": config, "models": models,
        "aggregation_version": AGGREGATION_VERSION,
    }).encode()).hexdigest()
    existing = session.execute(select(ExtractionRun).where(
        ExtractionRun.source_revision_id == revision.id,
        ExtractionRun.config_hash == config_hash,
        ExtractionRun.status.in_(("building", "running", "paused"))
    ).order_by(ExtractionRun.id.desc())
       .execution_options(populate_existing=True)).scalars().first()
    if existing is not None:
        return existing
    run = ExtractionRun(
        source_revision_id=revision.id, legacy_video_id=video.id,
        config_hash=config_hash, config_json=_json(config),
        model_manifest=_json(models), status="building")
    session.add(run)
    session.flush()
    return run


def _persist_observation(session: Session, run: ExtractionRun,
                         sample: FaceSample, thumbs_root: Path) -> ShadowObservation:
    observation = ShadowObservation(
        run_id=run.id, timestamp_sec=sample.timestamp_sec,
        bbox_x1=sample.bbox[0], bbox_y1=sample.bbox[1],
        bbox_x2=sample.bbox[2], bbox_y2=sample.bbox[3],
        det_score=sample.det_score, quality_score=sample.quality_score,
        pose_yaw=sample.pose_yaw, pose_pitch=sample.pose_pitch,
        pose_class=sample.pose_class,
        occlusion_score=sample.occlusion_score,
        clip_profile_prob=sample.clip_profile_prob,
        embedding=sample.embedding.tobytes())
    session.add(observation)
    session.flush()
    if sample.source_frame:
        data = np.fromfile(sample.source_frame, dtype=np.uint8)
        frame = cv2.imdecode(data, cv2.IMREAD_COLOR)
        if frame is not None:
            observation.source_frame_width = int(frame.shape[1])
            observation.source_frame_height = int(frame.shape[0])
            source_x1, source_y1, source_x2, source_y2 = sample.bbox
            source_width = max(1, int(frame.shape[1]))
            source_height = max(1, int(frame.shape[0]))
            bbox_width = max(0.0, source_x2 - source_x1)
            bbox_height = max(0.0, source_y2 - source_y1)
            expanded_x1 = max(0.0, source_x1 - 0.20 * bbox_width)
            expanded_x2 = min(float(source_width),
                              source_x2 + 0.20 * bbox_width)
            expanded_y1 = max(0.0, source_y1 - 0.45 * bbox_height)
            expanded_y2 = min(float(source_height),
                              source_y2 + 0.80 * bbox_height)
            if expanded_x2 <= expanded_x1 or expanded_y2 <= expanded_y1:
                raise ValueError(f"shadow observation {observation.id} crop is empty")
            scale = 320.0 / (expanded_y2 - expanded_y1)
            asset_width = max(1, int(round((expanded_x2 - expanded_x1) * scale)))
            observation.asset_x1 = (source_x1 - expanded_x1) * scale
            observation.asset_y1 = (source_y1 - expanded_y1) * scale
            observation.asset_x2 = (source_x2 - expanded_x1) * scale
            observation.asset_y2 = (source_y2 - expanded_y1) * scale
            image = cv2.resize(
                frame[int(round(expanded_y1)):int(round(expanded_y2)),
                      int(round(expanded_x1)):int(round(expanded_x2))],
                (asset_width, 320))
            ok, buffer = cv2.imencode(".jpg", image,
                                      [int(cv2.IMWRITE_JPEG_QUALITY), 82])
            if ok:
                relative = f"shadow/{run.id}/{observation.id}.jpg"
                path = thumbs_root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                buffer.tofile(str(path))
                observation.thumb_path = relative
                digest = hashlib.sha256(np.asarray(buffer)).hexdigest()
                observation.crop_hash = digest
                observation.source_asset_hash = digest
    session.flush()
    return observation


def _relaxed_samples(frames: list[Path], engine, offsets: tuple[float, ...] = (0.5,)
                     ) -> list[FaceSample]:
    """常规候选为空时的 shadow 复检：只保留最接近可用的单帧样本。"""
    candidates: list[FaceSample] = []
    for offset in offsets:
        for frame_index, frame_path in enumerate(frames):
            data = np.fromfile(str(frame_path), dtype=np.uint8)
            image = cv2.imdecode(data, cv2.IMREAD_COLOR)
            if image is None:
                continue
            frame_height, frame_width = image.shape[:2]
            for detection in engine.detect(
                    image, det_thresh=max(0.20, settings.det_threshold * 0.6)):
                if min(detection.bbox[2] - detection.bbox[0],
                       detection.bbox[3] - detection.bbox[1]) < settings.min_face_size * 0.6:
                    continue
                if (is_truncated(detection.bbox, frame_width, frame_height)
                        or kps_outside(detection.kps, frame_width, frame_height)):
                    continue
                quality = quality_score(image, detection.bbox)
                if not (0 <= quality <= 1 and 0 <= detection.det_score <= 1):
                    continue
                aligned = align_face(image, detection.kps)
                clip = engine.clip_probs(square_crop(image, detection.bbox)) if engine.clip_ready else None
                if clip and not 0 <= clip.profile_probability <= settings.clip_profile_max:
                    continue
                candidates.append(FaceSample(
                    bbox=detection.bbox, det_score=detection.det_score,
                    quality_score=quality,
                    clip_female_prob=clip.female_probability if clip else None,
                    clip_profile_prob=clip.profile_probability if clip else None,
                    female_prob=engine.female_prob(aligned),
                    timestamp_sec=frame_index * settings.sample_interval_sec + offset,
                    aligned=aligned, embedding=engine.embed(aligned),
                    source_frame=str(frame_path)))
    if not candidates:
        return []
    best = max(candidates, key=lambda sample: (
        sample.quality_score or 0.0, sample.det_score))
    return [best]


def execute_run(session: Session, run: ExtractionRun, engine, job: Job,
                thumbs_root: Path | None = None, detail=None) -> dict:
    root = thumbs_root or (Path(settings.data_dir) / "thumbs")
    video = session.get(Video, run.legacy_video_id)
    if video is None:
        raise RuntimeError(f"shadow video {run.legacy_video_id} is missing")
    _remove_shadow_rows(session, run.id, root)
    frames_dir = Path(settings.data_dir) / "frames" / "shadow" / str(run.id)
    try:
        frames = sample_frames(video.path, frames_dir / "base",
                               interval_sec=settings.sample_interval_sec,
                               ffmpeg_exe=settings.ffmpeg_exe)
        samples: list[FaceSample] = []
        for frame_index, frame_path in enumerate(frames):
            check_point(session, job)
            if detail is not None:
                detail(f"shadow run {run.id}: {len(samples) + 1}/{len(frames)} frames")
            data = np.fromfile(str(frame_path), dtype=np.uint8)
            image = cv2.imdecode(data, cv2.IMREAD_COLOR)
            if image is None:
                continue
            frame_samples = engine.process_frame(
                image, timestamp_sec=frame_index * settings.sample_interval_sec,
                det_thresh=settings.det_threshold,
                min_face=settings.min_face_size, min_quality=settings.min_quality,
                max_yaw_deg=settings.max_yaw_deg,
                max_pitch_deg=settings.max_pitch_deg,
                clip_profile_max=settings.clip_profile_max,
                source_frame=str(frame_path))
            samples.extend(frame_samples)
        if not samples:
            samples = _relaxed_samples(frames, engine)
        initial_groups = cluster_embeddings(
            np.stack([sample.embedding for sample in samples]) if samples else np.empty((0, 0)),
            threshold=settings.cluster_threshold,
            **frame_constraints(samples, settings.merge_cooccur_tolerance_sec))
        phase_samples = 0
        if (samples and settings.phase_resample_enabled
                and len(frames) <= settings.phase_resample_max_frames
                and len(initial_groups) <= settings.max_faces_per_person
                and _needs_phase_resample(initial_groups, samples)):
            start = len(samples)
            phase_samples += _collect_phase_samples(
                video, frames_dir, samples, engine, None, session, job, detail,
                (0.5,))
            _dedupe_phase_samples(samples, start)
            phase_samples += len(samples) - start
        if (samples and settings.phase_resample_enabled
                and len(frames) <= settings.phase_resample_max_frames
                and len(initial_groups) <= settings.max_faces_per_person
                and _needs_rare_frontal_resample(samples)):
            start = len(samples)
            phase_samples += _collect_phase_samples(
                video, frames_dir, samples, engine, None, session, job, detail,
                (0.25, 0.75))
            _dedupe_phase_samples(samples, start)
            phase_samples += len(samples) - start
        constraints = frame_constraints(samples, settings.merge_cooccur_tolerance_sec)
        groups = cluster_embeddings(
            np.stack([sample.embedding for sample in samples]) if samples else np.empty((0, 0)),
            threshold=settings.cluster_threshold,
            **constraints)
        selection = json.loads(run.config_json).get("gender_selection")
        groups, rejected = _gender_filter_detailed(groups, samples, selection)
        rescued_groups = 0
        if not groups and rejected:
            rescued = _rescue_group(rejected, samples)
            if rescued:
                groups = rescued
                rescued_groups = len(groups)
        if samples:
            embeddings = np.stack([sample.embedding for sample in samples])
            groups = merge_groups(
                embeddings, groups, threshold=settings.merge_threshold,
                review_threshold=settings.merge_review_threshold,
                sample_clean=[not sample.occlusion_score
                              or sample.occlusion_score < 0.6 for sample in samples],
                **constraints,
                singleton_threshold=settings.merge_singleton_threshold)
            max_per_person = settings.max_faces_per_person
            if max_per_person > 0 and len(groups) > max_per_person:
                groups = cap_groups(
                    embeddings, groups, max_per_person,
                    floor=settings.cap_merge_floor,
                    **constraints)
        observations = []
        for sample in samples:
            observation = _persist_observation(session, run, sample, root)
            observations.append((sample, observation))
        observation_ids = {index: observation.id for index, (_, observation) in enumerate(observations)}
        identity_count = 0
        review_rejected_groups = 0
        for group in groups:
            ranked = sorted(group, key=lambda index: _sample_rank(samples[index]))
            if not ranked:
                continue
            rep = observation_ids[ranked[0]]
            if settings.require_frontal_rep and samples[ranked[0]].pose_class != "frontal":
                review_rejected_groups += 1
                continue
            clean = [index for index in ranked if samples[index].quality_score is not None]
            mean = None
            if clean:
                mean = np.mean([samples[index].embedding for index in clean], axis=0)
            identity = ShadowIdentity(
                run_id=run.id, n_samples=len(group), rep_observation_id=rep,
                member_observation_ids=_json(
                    [observation_ids[index] for index in sorted(group)]),
                mean_embedding=(mean.astype(np.float32).tobytes() if mean is not None else None),
                quality_status=("eligible" if samples[ranked[0]].pose_class == "frontal"
                                else "review"),
                rank=identity_count + 1)
            session.add(identity)
            identity_count += 1
        run.result_summary = _json({
            "observations": len(samples), "identities": identity_count,
            "phase_samples": phase_samples,
            "gender_rejected_groups": len(rejected),
            "review_rejected_groups": review_rejected_groups,
            "rescued_groups": rescued_groups})
        run.error = None
        run.status = "ready"
        session.commit()
        return json.loads(run.result_summary)
    except Exception as exc:
        session.rollback()
        run = session.get(ExtractionRun, run.id)
        if run is None:
            raise
        run.status = "failed"
        run.error = f"{type(exc).__name__}: {exc}"
        session.commit()
        raise
    finally:
        try:
            import shutil
            shutil.rmtree(frames_dir, ignore_errors=True)
        except OSError:
            log.warning("shadow frame cleanup failed: run=%s", run.id)
