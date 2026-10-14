"""S2 shadow extraction API：只读对照与后台 generation 启动。"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import (ExtractionRun, Face, FaceIdentity, ShadowIdentity,
                           ShadowIdentityScore, ShadowObservation, ShadowScoreRun,
                           Video)
from app.db.session import get_db
from app.config import settings
from app.services import jobs as jobsvc
from app.services import shadow_extraction
from app.services import shadow_scores

router = APIRouter(prefix="/shadow", tags=["shadow"])


class ShadowStart(BaseModel):
    video_ids: list[int] = Field(min_length=1)


class ShadowRandomStart(BaseModel):
    count: int = Field(default=1, ge=1, le=20)


@router.get("/runs")
def list_runs(video_id: int | None = None, limit: int = 50,
              db: Session = Depends(get_db)) -> dict:
    stmt = select(ExtractionRun).order_by(ExtractionRun.id.desc()).limit(
        min(max(1, limit), 200))
    if video_id is not None:
        stmt = stmt.where(ExtractionRun.legacy_video_id == video_id)
    return {"items": [run_detail(run, db=db)
                      for run in db.execute(stmt).scalars()]}


@router.get("/runs/{run_id}")
def get_run(run_id: int, db: Session = Depends(get_db)) -> dict:
    run = db.get(ExtractionRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND", "message": f"shadow run {run_id} not found"})
    return run_detail(run, db=db)


@router.get("/runs/{run_id}/observations/{observation_id}.jpg")
def observation_thumb(run_id: int, observation_id: int,
                      db: Session = Depends(get_db)):
    observation = db.get(ShadowObservation, observation_id)
    if observation is None or observation.run_id != run_id or not observation.thumb_path:
        raise HTTPException(status_code=404, detail={
            "code": "THUMB_NOT_FOUND",
            "message": "shadow observation thumbnail not found"})
    path = Path(settings.data_dir) / "thumbs" / observation.thumb_path
    if not path.is_file():
        raise HTTPException(status_code=404, detail={
            "code": "THUMB_NOT_FOUND",
            "message": "shadow observation thumbnail not found"})
    return FileResponse(path, media_type="image/jpeg", headers={
        "Cache-Control": "public, max-age=31536000, immutable"})


@router.post("/start", status_code=202)
def start(body: ShadowStart, db: Session = Depends(get_db)) -> dict:
    if jobsvc.has_active_job(db, "shadow_extract"):
        raise HTTPException(status_code=409, detail={
            "code": "JOB_RUNNING",
            "message": "a shadow extraction job is already queued/running"})
    runs = []
    for video_id in dict.fromkeys(body.video_ids):
        video = db.get(Video, video_id)
        current_count = (
            db.execute(select(func.count()).select_from(FaceIdentity).where(
                FaceIdentity.video_id == video_id)).scalar_one()
            if video is not None else 0)
        if video is None or video.status != "done" or current_count == 0:
            continue
        run = shadow_extraction.create_run(db, video)
        if run.status == "failed":
            run.status = "building"
        db.flush()
        runs.append(run)
    if not runs:
        raise HTTPException(status_code=409, detail={
            "code": "NO_ELIGIBLE_VIDEOS",
            "message": "videos must be done and already have current faces"})
    jobs = jobsvc.submit_jobs(db, "shadow_extract", [{"run_id": run.id} for run in runs])
    db.commit()
    return {"job": jobsvc.job_detail(jobs[0]),
            "jobs": [jobsvc.job_detail(job) for job in jobs],
            "runs": [run_detail(run) for run in runs]}


@router.post("/start-random", status_code=202)
def start_random(body: ShadowRandomStart,
                 db: Session = Depends(get_db)) -> dict:
    if jobsvc.has_active_job(db, "shadow_extract"):
        raise HTTPException(status_code=409, detail={
            "code": "JOB_RUNNING",
            "message": "a shadow extraction job is already queued/running"})
    latest = select(ExtractionRun.legacy_video_id,
                    func.max(ExtractionRun.id).label("latest_run_id"))
    latest = latest.group_by(ExtractionRun.legacy_video_id).subquery()
    rows = db.execute(
        select(Video.id)
        .join(FaceIdentity, FaceIdentity.video_id == Video.id)
        .outerjoin(latest, latest.c.legacy_video_id == Video.id)
        .where(Video.status == "done")
        .group_by(Video.id, latest.c.latest_run_id)
        .order_by(func.random(), latest.c.latest_run_id.asc().nullsfirst(),
                  Video.id.asc())
        .limit(body.count)
    ).scalars().all()
    if not rows:
        raise HTTPException(status_code=409, detail={
            "code": "NO_ELIGIBLE_VIDEOS",
            "message": "videos must be done and already have current faces"})
    runs = []
    for video_id in rows:
        video = db.get(Video, video_id)
        run = shadow_extraction.create_run(db, video)
        if run.status == "failed":
            run.status = "building"
        db.flush()
        runs.append(run)
    jobs = jobsvc.submit_jobs(
        db, "shadow_extract", [{"run_id": run.id} for run in runs])
    db.commit()
    return {"jobs": [jobsvc.job_detail(job) for job in jobs],
            "runs": [run_detail(run) for run in runs]}


@router.post("/{run_id}/score", status_code=202)
def start_score(run_id: int, db: Session = Depends(get_db)) -> dict:
    if jobsvc.has_active_job(db, "shadow_score"):
        raise HTTPException(status_code=409, detail={
            "code": "JOB_RUNNING",
            "message": "a shadow scoring job is already queued/running"})
    extraction = db.get(ExtractionRun, run_id)
    if extraction is None:
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND", "message": f"shadow run {run_id} not found"})
    if extraction.status != "ready":
        raise HTTPException(status_code=409, detail={
            "code": "EXTRACTION_NOT_READY",
            "message": "shadow extraction run is not ready"})
    observations = db.execute(select(ShadowObservation).where(
        ShadowObservation.run_id == extraction.id)).scalars().all()
    if any(not observation.source_asset_hash or not observation.thumb_path
           or not observation.source_frame_width or not observation.source_frame_height
           or observation.asset_x1 is None or observation.asset_y1 is None
           or observation.asset_x2 is None or observation.asset_y2 is None
           for observation in observations):
        raise HTTPException(status_code=409, detail={
            "code": "LEGACY_SHADOW_INPUT",
            "message": "shadow run lacks SCUT source geometry; regenerate it before scoring"})
    score_run = shadow_scores.create_run(db, extraction)
    db.commit()
    job = jobsvc.submit_job(db, "shadow_score", {"run_id": score_run.id})
    return {"job": jobsvc.job_detail(job), "score_run": score_run_detail(score_run, db)}


@router.get("/score-runs/{score_run_id}")
def get_score_run(score_run_id: int, db: Session = Depends(get_db)) -> dict:
    run = db.get(ShadowScoreRun, score_run_id)
    if run is None:
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND",
            "message": f"shadow score run {score_run_id} not found"})
    return score_run_detail(run, db)


def run_detail(run: ExtractionRun, db: Session | None = None) -> dict:
    payload = {
        "id": run.id, "video_id": run.legacy_video_id,
        "source_revision_id": run.source_revision_id,
        "status": run.status, "config_hash": run.config_hash,
        "result": json.loads(run.result_summary) if run.result_summary else None,
        "error": run.error,
    }
    if db is not None:
        payload["current_identity_count"] = db.execute(
            select(func.count()).select_from(FaceIdentity).where(
                FaceIdentity.video_id == run.legacy_video_id)).scalar_one()
        current_video = db.get(Video, run.legacy_video_id)
        payload["current_status_message"] = (
            current_video.status_msg if current_video is not None else None)
        payload["current_representatives"] = [
            {"id": identity.id, "thumb": face.thumb_path}
            for identity in db.execute(select(FaceIdentity).where(
                FaceIdentity.video_id == run.legacy_video_id)).scalars()
            for face in [db.get(Face, identity.rep_face_id)]
        ]
        identities = db.execute(select(ShadowIdentity).where(
            ShadowIdentity.run_id == run.id).order_by(ShadowIdentity.rank)).scalars().all()
        payload["shadow_identities"] = [
            {"id": identity.id, "rank": identity.rank,
             "status": identity.quality_status, "n_samples": identity.n_samples,
             "observation_id": identity.rep_observation_id,
             "thumb": db.get(ShadowObservation, identity.rep_observation_id).thumb_path}
            for identity in identities]
        score_run = db.execute(select(ShadowScoreRun).where(
            ShadowScoreRun.extraction_run_id == run.id,
            ShadowScoreRun.status == "ready").order_by(
                ShadowScoreRun.id.desc())).scalars().first()
        if score_run is not None:
            payload["score_run"] = score_run_detail(score_run, db)
    return payload


def score_run_detail(run: ShadowScoreRun, db: Session) -> dict:
    identities = db.execute(select(ShadowIdentityScore).where(
        ShadowIdentityScore.run_id == run.id).order_by(
            ShadowIdentityScore.identity_id)).scalars().all()
    return {
        "id": run.id, "extraction_run_id": run.extraction_run_id,
        "status": run.status, "model_version": run.model_version,
        "model_hash": run.model_hash, "input_revision": run.input_revision,
        "feature_schema": run.feature_schema,
        "aggregation_version": run.aggregation_version,
        "result": json.loads(run.result_summary) if run.result_summary else None,
        "error": run.error,
        "identities": [
            {"identity_id": row.identity_id, "score": row.score,
             "observation_count": row.observation_count,
             "score_spread": row.score_spread}
            for row in identities],
    }
