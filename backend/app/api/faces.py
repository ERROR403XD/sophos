"""面容库查询 + 评分 + 两两对比（M3/M5；R5.2 下发 stream_url + 随机顺序）。

路由顺序注意：/faces/pair 必须先于 /faces/{identity_id} 声明。
"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator
from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import FaceIdentity, FaceScore, PairComparison, UserRating, Video
from app.db.session import get_db
from app.services import feedback_events
from app.services import scoring_inputs, streamer
from app.services.pairs import pick_pair

router = APIRouter(prefix="/faces", tags=["faces"])


def _latest_ratings(db: Session, identity_ids: list[int]) -> dict[int, str]:
    """每个 identity 最新数值分；thumbs 不再覆盖该展示字段。"""
    if not identity_ids:
        return {}
    rows = db.execute(
        select(UserRating.identity_id, UserRating.rating_value)
        .where(UserRating.identity_id.in_(identity_ids))
        .where(UserRating.rating_type == "score")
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
          my_rating: str | None = None, timestamp_sec: float | None = None, *,
          publication=(None, None), quality=None) -> dict:
    # R5：rep_thumb 带 ?v={updated_at} 内容版本——重处理重建 identity 后 URL
    # 变化，配合 thumbs 端点的 immutable 缓存头，浏览器可长缓存缩略图
    v = identity.updated_at or "0"
    # R5.2：评分/对比页直接播放——后端统一下发流地址与档位（与 videos API 同源）
    stream_url = stream_mode = hls_url = metadata_url = None
    if video is not None:
        stream_url = f"/api/videos/{video.id}/stream"
        metadata_url = f"/api/videos/{video.id}/metadata"
        hls_url = f"/api/videos/{video.id}/hls"  # R8(ADR-029)：移动端 HLS 会话
        stream_mode = streamer.decide_mode(
            video.path, video.vcodec, video.acodec, settings.transcode_enabled)
    version, run_id = publication
    ready = scoring_inputs.current_score(identity, score, quality, version, run_id)
    return {
        "id": identity.id,
        "video_id": identity.video_id,
        "video_filename": video.filename if video else None,
        "video_path": video.path if video else None,
        "stream_url": stream_url,
        "metadata_url": metadata_url,
        "hls_url": hls_url,
        "stream_mode": stream_mode,
        "duration_sec": video.duration_sec if video else None,  # R10：播放器钉真实总时长
        "rep_thumb": f"/api/thumbs/{identity.id}.jpg?v={v}",
        "timestamp_sec": timestamp_sec,
        "n_samples": identity.n_samples,
        "female_prob_mean": identity.female_prob_mean,  # R1(P1)：identity 级性别置信度
        "clip_female_mean": identity.clip_female_mean,  # R2：CLIP 第二意见（一致同意门控第二票）
        "occluded": bool(identity.occluded),            # R1(P2)：遮挡标记（auto/manual）
        "base_score": score.base_score if score else None,
        "personalized_score": score.personalized_score if ready else None,
        "personalized_status": "ready" if ready else "pending" if version else "inactive",
        "score_reference_run_id": run_id if version else None,
        "personalized_semantics": "published-reference-percentile",
        "my_rating": my_rating,
    }


def _rep_qualities(db: Session, identities: list[FaceIdentity]) -> dict:
    from app.db.models import Face
    identifiers = [identity.rep_face_id for identity in identities if identity.rep_face_id is not None]
    return dict(db.execute(select(Face.id, Face.quality_score).where(Face.id.in_(identifiers))).all())


@router.get("")
def list_faces(page: int = 1, page_size: int = 50, video_id: int | None = None,
               unrated: bool = False, order: str = "id",
               db: Session = Depends(get_db)) -> dict:
    """R5.2：order=random 时未评面容随机抽样（评分页不按 id 顺序刷屏）。"""
    if order not in ("id", "random"):
        raise HTTPException(status_code=400, detail={
            "code": "INVALID_ORDER", "message": "order must be id|random"})
    page = max(1, page)
    page_size = min(max(1, page_size), 200)
    filters = []
    if video_id is not None:
        filters.append(FaceIdentity.video_id == video_id)
    if unrated:
        # R5：NOT EXISTS 关联子查询替代 NOT IN (SELECT DISTINCT ...)——
        # 数十万 identity 规模下免物化整个已评集合，走 user_rating.identity_id 索引
        filters.append(~exists(
            select(UserRating.identity_id)
            .where(UserRating.identity_id == FaceIdentity.id)
            .correlate(FaceIdentity)))

    count_stmt = select(func.count()).select_from(FaceIdentity)
    for f in filters:
        count_stmt = count_stmt.where(f)
    total = db.execute(count_stmt).scalar_one()

    stmt = (select(FaceIdentity, Video, FaceScore)
            .outerjoin(Video, Video.id == FaceIdentity.video_id)
            .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id))
    for f in filters:
        stmt = stmt.where(f)
    if order == "random":
        # 随机序：先在过滤后的 id 上 ORDER BY random() 取一页，再按序取整行
        #（大库下每次取评是一批一次排序，换批才有新随机面——可接受）
        id_rows = db.execute(
            select(FaceIdentity.id).where(*filters)
            .order_by(func.random()).limit(page_size)).all()
        ids = [r[0] for r in id_rows]
        if not ids:
            rows = []
        else:
            by_id = {}
            for row in db.execute(
                    stmt.where(FaceIdentity.id.in_(ids))).all():
                by_id[row[0].id] = row
            rows = [by_id[i] for i in ids if i in by_id]
    else:
        stmt = stmt.order_by(FaceIdentity.id).offset((page - 1) * page_size).limit(page_size)
        rows = db.execute(stmt).all()
    ratings = _latest_ratings(db, [i.id for i, _, _ in rows])
    stamps = _rep_timestamps(db, [i.rep_face_id for i, _, _ in rows])
    qualities = _rep_qualities(db, [identity for identity, _, _ in rows])
    publication = scoring_inputs.active_publication(db)
    return {"items": [_item(i, v, s, ratings.get(i.id), stamps.get(i.rep_face_id),
                           publication=publication, quality=qualities.get(i.rep_face_id))
                      for i, v, s in rows],
            "total": total, "page": page, "page_size": page_size}


@router.get("/pair")
def get_pair(strategy: str | None = None, db: Session = Depends(get_db)) -> dict:
    """抽一对面容供两两对比（ADR-013；R4 默认 diverse，ADR-019）。

    - diverse：人物优先（明显不同人物 > 不同视频 > 分差小 > 随机）；
    - similar：分差接近优先；random：随机；
    - isolated_training：优先未进入盲标注的隔离训练身份。无可比对时 404 NO_PAIR。
    """
    if strategy is None:
        from app.services import runtime_settings
        strategy = ("isolated_training"
                    if runtime_settings.get_value(db, "prefer_isolated_training_pairs")
                    else "diverse")
    if strategy not in ("diverse", "similar", "random", "isolated_training"):
        raise HTTPException(status_code=400, detail={
            "code": "INVALID_STRATEGY",
            "message": "strategy must be diverse|similar|random|isolated_training: "
                       f"{strategy}"})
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
    qualities = _rep_qualities(db, [by_id[a][0], by_id[b][0]])
    publication = scoring_inputs.active_publication(db)
    return {"a": _item(*by_id[a], timestamp_sec=stamps.get(by_id[a][0].rep_face_id),
                       publication=publication, quality=qualities.get(by_id[a][0].rep_face_id)),
            "b": _item(*by_id[b], timestamp_sec=stamps.get(by_id[b][0].rep_face_id),
                       publication=publication, quality=qualities.get(by_id[b][0].rep_face_id))}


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
    request_id = body.get("request_id")
    if request_id is not None:
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise HTTPException(status_code=400, detail="invalid request_id")
        from sqlalchemy import update
        from app.db.models import FeedbackEvent, FeedbackSubject
        # 先获得写锁；事件保留幂等键，撤销后重试也不会复活旧对比。
        db.execute(update(FeedbackEvent).where(FeedbackEvent.request_id == request_id)
                   .values(request_id=FeedbackEvent.request_id))
        event = db.execute(select(FeedbackEvent).where(
            FeedbackEvent.request_id == request_id)).scalar_one_or_none()
        if event is not None:
            winner = db.get(FeedbackSubject, event.subject_id)
            loser = db.get(FeedbackSubject, event.other_subject_id)
            if (winner.legacy_identity_id, loser.legacy_identity_id) != (winner_id, loser_id):
                raise HTTPException(status_code=409, detail="request_id already used for another comparison")
            db.commit()
            return {"ok": True}
    pair = PairComparison(winner_identity_id=winner_id, loser_identity_id=loser_id)
    db.add(pair)
    db.flush()
    event = feedback_events.record_pair(db, pair)
    event.request_id = request_id
    db.commit()
    return {"ok": True}


@router.post("/pair/rate-both")
def rate_both(body: dict, db: Session = Depends(get_db)) -> dict:
    """对比页"同时好评/差评"（R12）：同一 verdict 给两张面容各写一条 thumbs 评分。

    body = {identity_ids: [a, b], verdict: "up"|"down"}；两行同一事务提交。
    """
    ids, verdict = body.get("identity_ids"), body.get("verdict")
    if (not isinstance(ids, list) or len(ids) != 2
            or not all(isinstance(i, int) for i in ids) or ids[0] == ids[1]):
        raise HTTPException(status_code=400, detail={
            "code": "INVALID_RATING",
            "message": "identity_ids must be two distinct ints"})
    if verdict not in ("up", "down"):
        raise HTTPException(status_code=400, detail={
            "code": "INVALID_RATING", "message": "verdict must be up|down"})
    for iid in ids:
        if db.get(FaceIdentity, iid) is None:
            raise HTTPException(status_code=404, detail={
                "code": "NOT_FOUND", "message": f"face identity {iid} not found"})
    for iid in ids:
        rating = UserRating(
            identity_id=iid, rating_type="thumbs", rating_value=verdict)
        db.add(rating)
        db.flush()
        feedback_events.record_rating(db, rating)
    db.commit()
    return {"ok": True, "rated": list(ids)}


@router.post("/undo")
def undo_last_action(db: Session = Depends(get_db)) -> dict:
    """撤销最近一次评分/对比（R12）——按 created_at 跨表取最新的一条删除。

    返回被撤销动作的细节，供前端"重来"：
    - kind=rating → {identity_id, type, value}（评分页把该面容放回队首重评）；
    - kind=pair   → {winner_id, loser_id}（对比页重新摆出这一对）。
    注意：评分/对比只影响个性化训练集（训练时读取），撤销不需要重算任何分数。
    """
    from app.services import preference_feedback, preference_partitions
    preference_partitions._lock(db)
    event = feedback_events.latest_undoable_event(db)
    if event is None:
        raise HTTPException(status_code=404, detail={
            "code": "NOTHING_TO_UNDO", "message": "no rating or comparison to undo"})
    if event.exposure_id:
        result = preference_feedback.undo(db, event.exposure_id)
        db.commit()
        return result
    if event.event_type == "pair":
        pair = db.execute(select(PairComparison).where(
            PairComparison.id == event.legacy_pair_id)).scalar_one_or_none()
        if pair is None:
            raise HTTPException(status_code=409, detail={
                "code": "EVENT_STATE", "message": "undo event has no legacy pair"})
        feedback_events.record_undo(db, event)
        response = {"kind": "pair", "winner_id": pair.winner_identity_id,
                    "loser_id": pair.loser_identity_id}
        db.delete(pair)
        db.commit()
        return response
    rating = db.execute(select(UserRating).where(
        UserRating.id == event.legacy_rating_id)).scalar_one_or_none()
    if rating is None:
        raise HTTPException(status_code=409, detail={
            "code": "EVENT_STATE", "message": "undo event has no legacy rating"})
    feedback_events.record_undo(db, event)
    response = {"kind": "rating", "identity_id": rating.identity_id,
                "type": rating.rating_type, "value": rating.rating_value}
    db.delete(rating)
    db.commit()
    return response


class RatingIn(BaseModel):
    type: str            # score | thumbs
    value: str | int

    @field_validator("type")
    @classmethod
    def _type(cls, v: str) -> str:
        if v not in ("score", "thumbs"):
            raise ValueError("type must be score|thumbs")
        return v


class VideoRatingIn(BaseModel):
    video_id: int
    verdict: str

    @field_validator("verdict")
    @classmethod
    def _verdict(cls, v: str) -> str:
        if v not in ("up", "down"):
            raise ValueError("verdict must be up|down")
        return v


@router.post("/rate-video")
def rate_video_faces(body: VideoRatingIn, db: Session = Depends(get_db)) -> dict:
    """对单个视频内已提取的全部面容写入同一条好评/差评。"""
    if db.get(Video, body.video_id) is None:
        raise HTTPException(status_code=404, detail={
            "code": "VIDEO_NOT_FOUND", "message": f"video {body.video_id} not found"})
    identity_ids = db.execute(
        select(FaceIdentity.id)
        .where(FaceIdentity.video_id == body.video_id)
        .order_by(FaceIdentity.id)
    ).scalars().all()
    if not identity_ids:
        raise HTTPException(status_code=409, detail={
            "code": "NO_FACES", "message": "this video has no extracted faces"})
    for identity_id in identity_ids:
        rating = UserRating(identity_id=identity_id, rating_type="thumbs",
                            rating_value=body.verdict)
        db.add(rating)
        db.flush()
        feedback_events.record_rating(db, rating)
    db.commit()
    return {"ok": True, "video_id": body.video_id,
            "rated": identity_ids}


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
    rating = UserRating(identity_id=identity_id, rating_type=body.type,
                        rating_value=value)
    db.add(rating)
    db.flush()
    feedback_events.record_rating(db, rating)
    db.commit()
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
        **_item(identity, video, score, ratings.get(identity_id),
                publication=scoring_inputs.active_publication(db), quality=rep.quality_score if rep else None),
        "timestamp_sec": rep.timestamp_sec if rep else None,
        "rep_quality": rep.quality_score if rep else None,
    }
