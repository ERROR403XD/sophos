"""日常偏好入口；响应不带模型预测。"""
from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.config import settings
from app.db.models import PreferenceUpdate
from app.services import jobs, preference_feedback, preference_updates, scoring_inputs

router = APIRouter(prefix="/preference", tags=["preference"])


class ExposureIn(BaseModel):
    mode: Literal["single", "pair"] = "single"
    source: Literal["random", "diverse", "browse"] = "random"
    identity_ids: list[int] | None = Field(default=None, max_length=2)


class AnswerIn(BaseModel):
    answer: str
    score: int | None = Field(default=None, strict=True, ge=1, le=10)


class UpdateIn(BaseModel):
    request_id: str = Field(min_length=8, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")


@contextmanager
def _errors():
    try:
        yield
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/exposures", status_code=201)
def create(body: ExposureIn, db: Session = Depends(get_db)) -> dict:
    with _errors():
        exposure = preference_feedback.create(db, mode=body.mode, source=body.source,
                                              identity_ids=body.identity_ids)
        result = preference_feedback.detail(db, exposure)
        db.commit()
        return result


@router.get("/exposures/{exposure_id}")
def get(exposure_id: str, db: Session = Depends(get_db)) -> dict:
    with _errors():
        return preference_feedback.detail(db, preference_feedback.get(db, exposure_id))


@router.get("/exposures/{exposure_id}/asset/{side}")
def asset(exposure_id: str, side: str, db: Session = Depends(get_db)) -> Response:
    with _errors():
        content = preference_feedback.asset(db, preference_feedback.get(db, exposure_id), side)
        return Response(content, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})


@router.post("/exposures/{exposure_id}/answer")
def answer(exposure_id: str, body: AnswerIn, db: Session = Depends(get_db)) -> dict:
    with _errors():
        result = preference_feedback.answer(db, exposure_id, body.answer, body.score)
        db.commit()
        return result


@router.post("/exposures/{exposure_id}/undo")
def undo(exposure_id: str, db: Session = Depends(get_db)) -> dict:
    with _errors():
        result = preference_feedback.undo(db, exposure_id)
        db.commit()
        return result


@router.get("/exposures/{exposure_id}/preview/{side}")
def preview(exposure_id: str, side: str, page: int = 1, db: Session = Depends(get_db)) -> dict:
    with _errors():
        result = preference_feedback.preview(db, preference_feedback.get(db, exposure_id), side, page)
        db.commit()
        return result


@router.post("/updates", status_code=202)
def check_update(body: UpdateIn, db: Session = Depends(get_db)) -> dict:
    with _errors():
        return preference_updates.detail(db, preference_updates.submit(db, body.request_id))


@router.get("/updates")
def updates(db: Session = Depends(get_db)) -> dict:
    latest = db.scalars(select(PreferenceUpdate).order_by(PreferenceUpdate.id.desc()).limit(1)).first()
    version, run_id = scoring_inputs.active_publication(db)
    return {"active_version": version, "active_run_id": run_id,
            "latest": preference_updates.detail(db, latest) if latest else None}


@router.get("/updates/{update_id}")
def update_detail(update_id: int, db: Session = Depends(get_db)) -> dict:
    with _errors():
        update = db.get(PreferenceUpdate, update_id)
        if update is None:
            raise LookupError("更新记录不存在")
        return preference_updates.detail(db, update)


@router.post("/updates/{update_id}/apply", status_code=202)
def apply_update(update_id: int, db: Session = Depends(get_db)) -> dict:
    with _errors():
        job = preference_updates.apply(db, settings.final_models_dir(), update_id)
        return {"job": jobs.job_detail(job)}
