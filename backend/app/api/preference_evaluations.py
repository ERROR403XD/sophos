"""Independent preference evaluation API."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import FeatureCacheRun, PreferenceEvaluationRun
from app.db.session import get_db
from app.services import feature_cache, jobs as jobsvc
from app.services import preference_evaluations

router = APIRouter(prefix="/preference-evaluations", tags=["preference-evaluations"])


class EvaluationIn(BaseModel):
    model_version: str | None = Field(default=None, pattern=r"^v[0-9]+$")


@router.post("/runs", status_code=201)
def create_run(body: EvaluationIn, db: Session = Depends(get_db)) -> dict:
    try:
        run = preference_evaluations.evaluate_model(
            db, settings.final_models_dir(), body.model_version)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail={
            "code": "EVALUATION_NOT_READY", "message": str(exc)}) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail={
            "code": "MODEL_NOT_FOUND", "message": str(exc)}) from exc
    return preference_evaluations.run_detail(db, run)


@router.get("/runs")
def list_runs(limit: int = 20, db: Session = Depends(get_db)) -> dict:
    runs = db.execute(
        select(PreferenceEvaluationRun)
        .order_by(PreferenceEvaluationRun.id.desc())
        .limit(min(max(1, limit), 100))).scalars().all()
    return {"items": [preference_evaluations.run_detail(db, run)
                      for run in runs]}


@router.get("/runs/{run_id}")
def get_run(run_id: int, db: Session = Depends(get_db)) -> dict:
    run = db.get(PreferenceEvaluationRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND", "message": f"evaluation run {run_id} not found"})
    return preference_evaluations.run_detail(db, run)


@router.post("/feature-caches", status_code=202)
def start_feature_cache(db: Session = Depends(get_db)) -> dict:
    if jobsvc.has_active_job(db, "feature_cache"):
        raise HTTPException(status_code=409, detail={
            "code": "JOB_RUNNING",
            "message": "a feature cache job is already queued/running"})
    ready = db.execute(
        select(FeatureCacheRun).where(FeatureCacheRun.status == "ready")
        .order_by(FeatureCacheRun.id.desc())).scalars().first()
    if ready is not None and ready.input_revision == feature_cache._input_revision(db):
        return {"job": None, "run": ready.result_summary}
    run = feature_cache.create_run(db)
    job = jobsvc.submit_job(db, "feature_cache", {"run_id": run.id})
    return {"job": jobsvc.job_detail(job), "run_id": run.id}
