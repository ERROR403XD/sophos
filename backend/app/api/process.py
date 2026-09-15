"""人脸处理流水线触发（M3）。"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.services.jobs import has_active_job, job_detail, submit_job

router = APIRouter(tags=["process"])


@router.post("/process/start", status_code=202)
def start_process(db: Session = Depends(get_db)) -> dict:
    if has_active_job(db, "process"):
        raise HTTPException(status_code=409, detail={
            "code": "JOB_RUNNING",
            "message": "a process job is already queued/running",
        })
    job = submit_job(db, "process")
    return {"job": job_detail(job)}
