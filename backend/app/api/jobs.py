"""任务查询（M2）。"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Job
from app.db.session import get_db
from app.services.jobs import job_detail

router = APIRouter(prefix="/jobs", tags=["jobs"])


@router.get("")
def list_jobs(active: bool = False, limit: int = 50,
              db: Session = Depends(get_db)) -> dict:
    stmt = select(Job).order_by(Job.id.desc()).limit(min(max(1, limit), 200))
    if active:
        stmt = stmt.where(Job.status.in_(("queued", "running")))
    rows = db.execute(stmt).scalars().all()
    return {"items": [job_detail(j) for j in rows]}


@router.get("/{job_id}")
def get_job(job_id: int, db: Session = Depends(get_db)) -> dict:
    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND", "message": f"job {job_id} not found",
        })
    return job_detail(job)
