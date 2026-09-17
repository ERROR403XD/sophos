"""面容库查询 + 评分 + 两两对比（M3/M5）。

路由顺序注意：/faces/pair 必须先于 /faces/{identity_id} 声明。
"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import FaceIdentity, FaceScore, PairComparison, UserRating, Video
from app.db.session import get_db
from app.services.pairs import pick_pair

router = APIRouter(prefix="/faces", tags=["faces"])


def _latest_ratings(db: Session, identity_ids: list[int]) -> dict[int, str]:
    """每个 identity 最新一条评分（任意 type），无则缺失。"""
    if not identity_ids:
        return {}
    rows = db.execute(
        select(UserRating.identity_id, UserRating.rating_value)
        .where(UserRating.identity_id.in_(identity_ids))
        .order_by(UserRating.id.desc())
    ).all()
    latest: dict[int, str] = {}
    for iid, val in rows:
        if iid not in latest:
            latest[iid] = val
    return latest


def _rep_timestamps(db: Session, rep_face_ids: list[int | None]) -> dict[int, float | None]:
    """rep_face_id -> timestamp_sec 批量查询。"""
    ids = [i for i in rep_face_ids if i is not None]
    if not ids:
        return {}
    from app.db.models import Face
    rows = db.execute(select(Face.id, Face.timestamp_sec).where(Face.id.in_(ids))).all()
    return dict(rows)


def _item(identity: FaceIdentity, video: Video | None, score: FaceScore | None,
          my_rating: str | None = None, timestamp_sec: float | None = None) -> dict:
    return {
        "id": identity.id,
        "video_id": identity.video_id,
        "video_filename": video.filename if video else None,
        "rep_thumb": f"/api/thumbs/{identity.id}.jpg",
        "timestamp_sec": timestamp_sec,
        "n_samples": identity.n_samples,
        "female_prob_mean": identity.female_prob_mean,  # R1(P1)：identity 级性别置信度
        "clip_female_mean": identity.clip_female_mean,  # R2：CLIP 第二意见（一致同意门控第二票）
        "occluded": bool(identity.occluded),            # R1(P2)：遮挡标记（auto/manual）
        "base_score": score.base_score if score else None,
        "personalized_score": score.personalized_score if score else None,
        "my_rating": my_rating,
    }


@router.get("")
def list_faces(page: int = 1, page_size: int = 50, video_id: int | None = None,
               unrated: bool = False, db: Session = Depends(get_db)) -> dict:
    page = max(1, page)
    page_size = min(max(1, page_size), 200)
    filters = []
    if video_id is not None:
        filters.append(FaceIdentity.video_id == video_id)
    if unrated:
        filters.append(FaceIdentity.id.not_in(select(UserRating.identity_id).distinct()))

    count_stmt = select(func.count()).select_from(FaceIdentity)
    for f in filters:
        count_stmt = count_stmt.where(f)
    total = db.execute(count_stmt).scalar_one()

    stmt = (select(FaceIdentity, Video, FaceScore)
            .outerjoin(Video, Video.id == FaceIdentity.video_id)
            .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id))
    for f in filters:
        stmt = stmt.where(f)
    stmt = stmt.order_by(FaceIdentity.id).offset((page - 1) * page_size).limit(page_size)
    rows = db.execute(stmt).all()
    ratings = _latest_ratings(db, [i.id for i, _, _ in rows])
    stamps = _rep_timestamps(db, [i.rep_face_id for i, _, _ in rows])
    return {"items": [_item(i, v, s, ratings.get(i.id), stamps.get(i.rep_face_id))
                      for i, v, s in rows],
            "total": total, "page": page, "page_size": page_size}


@router.get("/pair")
def get_pair(strategy: str = "diverse", db: Session = Depends(get_db)) -> dict:
    """抽一对面容供两两对比（ADR-013；R4 默认 diverse，ADR-019）。

    - diverse：人物优先（明显不同人物 > 不同视频 > 分差小 > 随机）；
    - similar：分差接近优先；random：随机。无可比对时 404 NO_PAIR。
    """
    if strategy not in ("diverse", "similar", "random"):
        raise HTTPException(status_code=400, detail={
            "code": "INVALID_STRATEGY",
            "message": f"strategy must be diverse|similar|random: {strategy}"})
    picked = pick_pair(db, strategy=strategy)
    if picked is None:
        raise HTTPException(status_code=404, detail={
            "code": "NO_PAIR", "message": "no comparable face pair available"})
    rows = db.execute(
        select(FaceIdentity, Video, FaceScore)
        .outerjoin(Video, Video.id == FaceIdentity.video_id)
        .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id)
        .where(FaceIdentity.id.in_(picked))
    ).all()
    by_id = {i.id: (i, v, s) for i, v, s in rows}
    a, b = picked
    stamps = _rep_timestamps(db, [by_id[a][0].rep_face_id, by_id[b][0].rep_face_id])
    return {"a": _item(*by_id[a], timestamp_sec=stamps.get(by_id[a][0].rep_face_id)),
            "b": _item(*by_id[b], timestamp_sec=stamps.get(by_id[b][0].rep_face_id))}


def _maybe_autotrain(db: Session) -> None:
    """ADR-008 自动触发：累计评分+对比数达到门槛且恰为 auto_train_every 整数倍时，
    自动提交训练任务（不自动启用版本）。"""
    from sqlalchemy import func

    from app.config import settings
    from app.db.models import PairComparison
    from app.services.jobs import has_active_job, submit_job
    from app.services.personalizer import MIN_TOTAL_SAMPLES

    n_rating = db.execute(select(func.count()).select_from(UserRating)).scalar_one()
    n_pair = db.execute(select(func.count()).select_from(PairComparison)).scalar_one()
    total = n_rating + n_pair
    if (total >= MIN_TOTAL_SAMPLES and settings.auto_train_every > 0
            and total % settings.auto_train_every == 0
            and not has_active_job(db, "train")):
        submit_job(db, "train")


@router.post("/pair/compare", status_code=200)
def compare_pair(body: dict, db: Session = Depends(get_db)) -> dict:
    """记录对比结果 {winner_id, loser_id}。"""
    winner_id, loser_id = body.get("winner_id"), body.get("loser_id")
    if not isinstance(winner_id, int) or not isinstance(loser_id, int):
        raise HTTPException(status_code=400, detail={
            "code": "INVALID_RATING", "message": "winner_id/loser_id must be int"})
    if winner_id == loser_id:
        raise HTTPException(status_code=400, detail={
            "code": "INVALID_RATING", "message": "winner and loser must differ"})
    if db.get(FaceIdentity, winner_id) is None or db.get(FaceIdentity, loser_id) is None:
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND", "message": "face identity not found"})
    db.add(PairComparison(winner_identity_id=winner_id, loser_identity_id=loser_id))
    db.commit()
    _maybe_autotrain(db)
    return {"ok": True}


class RatingIn(BaseModel):
    type: str            # score | thumbs
    value: str | int

    @field_validator("type")
    @classmethod
    def _type(cls, v: str) -> str:
        if v not in ("score", "thumbs"):
            raise ValueError("type must be score|thumbs")
        return v


@router.post("/{identity_id}/occlusion")
def set_occlusion(identity_id: int, body: dict, db: Session = Depends(get_db)) -> dict:
    """R1(P2)：人工遮挡标记 {occluded: bool}，写 occluded + occluded_source='manual'。

    遮挡面容保留在库内可评分（偏好信号），仅影响个性化训练集
    （fully-occluded 无干净样本时被 personalizer 剔除——见 pipeline 写库口径）。
    manual 覆盖 auto。
    """
    identity = db.get(FaceIdentity, identity_id)
    if identity is None:
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND", "message": f"face identity {identity_id} not found"})
    occluded = body.get("occluded")
    if not isinstance(occluded, bool):
        raise HTTPException(status_code=400, detail={
            "code": "INVALID_REQUEST", "message": "occluded must be bool"})
    identity.occluded = 1 if occluded else 0
    identity.occluded_source = "manual"
    db.commit()
    return {"ok": True, "occluded": bool(identity.occluded)}


@router.post("/{identity_id}/rating")
def rate_face(identity_id: int, body: RatingIn, db: Session = Depends(get_db)) -> dict:
    if db.get(FaceIdentity, identity_id) is None:
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND", "message": f"face identity {identity_id} not found"})
    if body.type == "score":
        try:
            v = int(body.value)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={  # noqa: B904
                "code": "INVALID_RATING", "message": "score value must be 1-10"})
        if not 1 <= v <= 10:
            raise HTTPException(status_code=400, detail={
                "code": "INVALID_RATING", "message": "score value must be 1-10"})
        value = str(v)
    else:  # thumbs
        if body.value not in ("up", "down"):
            raise HTTPException(status_code=400, detail={
                "code": "INVALID_RATING", "message": "thumbs value must be up|down"})
        value = str(body.value)
    db.add(UserRating(identity_id=identity_id, rating_type=body.type, rating_value=value))
    db.commit()
    _maybe_autotrain(db)
    return {"ok": True}


@router.get("/{identity_id}")
def get_face(identity_id: int, db: Session = Depends(get_db)) -> dict:
    row = db.execute(
        select(FaceIdentity, Video, FaceScore)
        .outerjoin(Video, Video.id == FaceIdentity.video_id)
        .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id)
        .where(FaceIdentity.id == identity_id)
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND", "message": f"face identity {identity_id} not found"})
    identity, video, score = row
    rep = None
    if identity.rep_face_id:
        from app.db.models import Face
        rep = db.get(Face, identity.rep_face_id)
    ratings = _latest_ratings(db, [identity_id])
    return {
        **_item(identity, video, score, ratings.get(identity_id)),
        "timestamp_sec": rep.timestamp_sec if rep else None,
        "rep_quality": rep.quality_score if rep else None,
    }
