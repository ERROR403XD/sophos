"""S4 blind A/B annotation API; responses omit preference predictions."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import BlindAnnotationPair, BlindAnnotationSession, FaceIdentity
from app.db.session import get_db
from app.services import blind_annotations

router = APIRouter(prefix="/blind", tags=["blind"])


class BlindSessionIn(BaseModel):
    pair_count: int = Field(ge=1, le=500)
    strategy: str = "random"


class BlindAnswerIn(BaseModel):
    answer: str


@router.post("/sessions", status_code=201)
def create_session(body: BlindSessionIn, db: Session = Depends(get_db)) -> dict:
    if body.strategy not in blind_annotations.VALID_STRATEGIES:
        raise HTTPException(status_code=400, detail={
            "code": "INVALID_STRATEGY",
            "message": "strategy must be random|stratified"})
    try:
        session = blind_annotations.create_session(
            db, requested_pairs=body.pair_count, strategy=body.strategy)
    except ValueError as exc:
        code = ("NOT_ENOUGH_IDENTITIES" if "at least two" in str(exc)
                else "PAIR_POOL_EXHAUSTED")
        raise HTTPException(status_code=409, detail={
            "code": code, "message": str(exc)}) from exc
    return blind_annotations.session_detail(db, session)


@router.get("/sessions")
def list_sessions(limit: int = 20, db: Session = Depends(get_db)) -> dict:
    sessions = db.execute(
        select(BlindAnnotationSession).order_by(BlindAnnotationSession.id.desc())
        .limit(min(max(1, limit), 100))).scalars().all()
    return {"items": [blind_annotations.session_detail(db, session)
                      for session in sessions]}


@router.get("/sessions/{session_id}")
def get_session(session_id: int, db: Session = Depends(get_db)) -> dict:
    session = db.get(BlindAnnotationSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND", "message": f"blind session {session_id} not found"})
    return blind_annotations.session_detail(db, session)


@router.get("/sessions/{session_id}/next")
def get_next_pair(session_id: int, db: Session = Depends(get_db)) -> dict:
    session = db.get(BlindAnnotationSession, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND", "message": f"blind session {session_id} not found"})
    pair = blind_annotations.next_pair(db, session_id)
    return {
        "pair": blind_annotations.pair_detail(db, pair) if pair else None,
        "session": blind_annotations.session_detail(db, session),
    }


@router.post("/pairs/{pair_id}/answer")
def answer(pair_id: int, body: BlindAnswerIn,
           db: Session = Depends(get_db)) -> dict:
    if body.answer not in blind_annotations.VALID_ANSWERS:
        raise HTTPException(status_code=400, detail={
            "code": "INVALID_ANSWER",
            "message": ("answer must be prefer_left|prefer_right|tie|unclear|skip")})
    try:
        pair = blind_annotations.answer_pair(db, pair_id, body.answer)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND", "message": str(exc)}) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail={
            "code": "PAIR_RESOLVED", "message": str(exc)}) from exc
    return {
        "pair_id": pair.id,
        "answer": pair.answer,
        "status": pair.status,
        "session": blind_annotations.session_detail(
            db, db.get(BlindAnnotationSession, pair.session_id)),
    }


@router.get("/pairs/{pair_id}/preview/{side}")
def preview(pair_id: int, side: str, page: int = 1,
            db: Session = Depends(get_db)) -> dict:
    pair = db.get(BlindAnnotationPair, pair_id)
    if pair is None or side not in ("left", "right"):
        raise HTTPException(status_code=404, detail="blind pair or side not found")
    identity = db.get(FaceIdentity, getattr(pair, f"{side}_identity_id"))
    if identity is None:
        raise HTTPException(status_code=404, detail="blind identity not found")
    ids = db.execute(select(FaceIdentity.id).where(
        FaceIdentity.video_id == identity.video_id).order_by(FaceIdentity.id)
        .offset((max(1, page) - 1) * 50).limit(51)).scalars().all()
    return {"items": [blind_annotations._blind_item(db, iid, None) for iid in ids[:50]],
            "has_more": len(ids) > 50}
