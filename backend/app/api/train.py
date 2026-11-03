"""接续训练 API（M6）；R11 增加个性化模型导出/导入。"""
import hashlib
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.session import get_db
from app.db.models import ScoreRun
from app.services import personalizer
from app.services.jobs import has_active_job, job_detail, submit_job
from app.services.personalizer import active_version, list_versions

router = APIRouter(prefix="/train", tags=["train"])


@router.post("/start", status_code=202)
def start_train(db: Session = Depends(get_db)) -> dict:
    if has_active_job(db, "train"):
        raise HTTPException(status_code=409, detail={
            "code": "JOB_RUNNING", "message": "a train job is already queued/running"})
    job = submit_job(db, "train")
    return {"job": job_detail(job)}


@router.get("/status")
def train_status(db: Session = Depends(get_db)) -> dict:
    """最新一次训练任务 + 当前启用版本。"""
    from app.db.models import Job
    job_row = db.execute(
        select(Job).where(Job.type == "train").order_by(Job.id.desc()).limit(1)
    ).scalar_one_or_none()
    return {
        "active_version": active_version(db),
        "last_job": job_detail(job_row) if job_row else None,
    }


@router.get("/score-runs")
def published_score_runs(db: Session = Depends(get_db)) -> dict:
    rows = db.execute(select(ScoreRun).where(ScoreRun.activated_at.is_not(None))
                      .order_by(ScoreRun.id.desc()).limit(50)).scalars()
    return {"items": [{"id": row.id, "model_version": row.model_version,
                       "status": row.status, "activated_at": row.activated_at,
                       "restorable": bool(row.model_hash and row.model_version)} for row in rows]}


@router.post("/restore-score-run/{run_id}", status_code=202)
def restore_score_run(run_id: int, db: Session = Depends(get_db)) -> dict:
    from app.services import score_runs
    run = db.get(ScoreRun, run_id)
    if run is None or not run.activated_at or not run.model_hash or not run.model_version:
        raise HTTPException(status_code=409, detail={
            "code": "RESTORE_UNAVAILABLE", "message": "only a previously published model run can be restored"})
    if has_active_job(db, "activate") or has_active_job(db, "deactivate"):
        raise HTTPException(status_code=409, detail={
            "code": "ACTIVATE_RUNNING", "message": "a publication change is already queued/running"})
    job = submit_job(db, "activate", {"restore_run_id": run_id,
                                     "expected_previous_run": score_runs.active_run_id(db)})
    return {"job": job_detail(job)}


@router.get("/versions")
def versions(db: Session = Depends(get_db)) -> dict:
    active = active_version(db)
    items = []
    for meta in list_versions(settings.final_models_dir()):
        meta["active"] = meta.get("version") == active
        items.append(meta)
    return {"versions": items, "active_version": active,
            "min_samples": None}  # 门槛见 personalizer.MIN_TOTAL_SAMPLES


@router.post("/activate/{version}", status_code=202)
def activate_version(version: str,
                    evaluation_run_id: Annotated[int, Body(embed=True)],
                     db: Session = Depends(get_db)) -> dict:
    """显式启用模型；必须引用同版本、同模型哈希的独立评估 run。"""
    if not personalizer.version_exists(settings.final_models_dir(), version):
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND", "message": f"version not found: {version}"})
    from app.services.preference_evaluations import require_activation_evaluation
    model_path = settings.final_models_dir() / "personalizer" / f"{version}.npz"
    model_hash = hashlib.sha256(model_path.read_bytes()).hexdigest()
    try:
        require_activation_evaluation(db, version, model_hash, evaluation_run_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail={
            "code": "EVALUATION_GATE_FAILED", "message": str(exc)}) from exc
    if has_active_job(db, "activate") or has_active_job(db, "deactivate"):
        raise HTTPException(status_code=409, detail={
            "code": "ACTIVATE_RUNNING",
            "message": "an activate/deactivate job is already queued/running"})
    job = submit_job(db, "activate", {
        "version": version, "evaluation_run_id": evaluation_run_id,
        "model_hash": model_hash})
    return {"job": job_detail(job)}


@router.post("/deactivate", status_code=202)
def deactivate_version(db: Session = Depends(get_db)) -> dict:
    """停用个性化模型（R14 任务化）：清全库个性化分 + 聚合回退，后台执行。"""
    if has_active_job(db, "deactivate") or has_active_job(db, "activate"):
        raise HTTPException(status_code=409, detail={
            "code": "ACTIVATE_RUNNING",
            "message": "an activate/deactivate job is already queued/running"})
    job = submit_job(db, "deactivate")
    return {"job": job_detail(job)}


@router.get("/versions/{version}/export")
def export_version(version: str) -> Response:
    """导出一个个性化模型版本为单个 zip（模型参数 + 训练指标，几 KB）。"""
    try:
        data, filename = personalizer.export_version(settings.final_models_dir(), version)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail={  # noqa: B904
            "code": "NOT_FOUND", "message": f"version not found: {version}"})
    except ValueError as exc:
        raise HTTPException(status_code=500, detail={  # noqa: B904
            "code": "EXPORT_CORRUPT", "message": str(exc)})
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.post("/import")
async def import_version(file: UploadFile) -> dict:
    """导入导出包为新版本（版本号冲突自动重编号）；**不自动启用**——启用是显式动作。"""
    payload = await file.read()
    try:
        meta = personalizer.import_version(settings.final_models_dir(), payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={  # noqa: B904
            "code": "INVALID_EXPORT", "message": str(exc)})
    return {"ok": True, "meta": meta}
