"""视频列表 / 详情 / Range 流式播放（M2；R1 增 library 筛选 + 播放三档 ADR-015）。

分数字段由 M4 的 aggregator 填充；当前 LEFT JOIN video_score 返回 null。
"""
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import Video, VideoScore
from app.db.session import get_db
from app.services import streamer

router = APIRouter(prefix="/videos", tags=["videos"])

SORTABLE = {
    "final_score": VideoScore.final_score,
    "base_final": VideoScore.base_final,
    "updated_at": Video.updated_at,
    "filename": Video.filename,
    "size_bytes": Video.size_bytes,
    "duration_sec": Video.duration_sec,
}


def _score_payload(score: VideoScore | None) -> dict:
    # 注意：不含 identity_count，避免覆盖 video 行的面容数（M2 曾因此返回 null）
    return {
        "final_score": score.final_score if score else None,
        "base_final": score.base_final if score else None,
        "personalized_final": score.personalized_final if score else None,
        "score_updated_at": score.updated_at if score else None,
    }


def _item(video: Video, score: VideoScore | None) -> dict:
    return {
        "id": video.id,
        "path": video.path,
        "filename": video.filename,
        "dir_path": video.dir_path,
        "duration_sec": video.duration_sec,
        "size_bytes": video.size_bytes,
        "status": video.status,
        "identity_count": video.identity_count,
        "stream_mode": streamer.decide_mode(
            video.path, video.vcodec, video.acodec, settings.transcode_enabled),
        "updated_at": video.updated_at,
        **_score_payload(score),
    }


@router.get("")
def list_videos(page: int = 1, page_size: int = 50, q: str | None = None,
                status: str | None = None, library: str | None = None,
                sort: str = "final_score", order: str = "desc",
                db: Session = Depends(get_db)) -> dict:
    """R1(P5)：library = 工作目录（dir_path）精确匹配，与 q/status 叠加。"""
    page = max(1, page)
    page_size = min(max(1, page_size), 200)
    filters = []
    if q:
        filters.append(Video.filename.contains(q))
    if status:
        filters.append(Video.status == status)
    if library:
        filters.append(Video.dir_path == library)

    count_stmt = select(func.count()).select_from(Video)
    for f in filters:
        count_stmt = count_stmt.where(f)
    total = db.execute(count_stmt).scalar_one()

    stmt = select(Video, VideoScore).outerjoin(VideoScore, VideoScore.video_id == Video.id)
    for f in filters:
        stmt = stmt.where(f)
    col = SORTABLE.get(sort, SORTABLE["final_score"])
    stmt = stmt.order_by(col.desc() if order == "desc" else col.asc(), Video.id.desc())
    rows = db.execute(stmt.offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [_item(v, s) for v, s in rows],
            "total": total, "page": page, "page_size": page_size}


@router.get("/libraries")
def list_libraries(db: Session = Depends(get_db)) -> dict:
    """R1(P5)：库下拉选项 = DB 内 distinct dir_path（含已删除工作目录的历史库）。

    前端与 GET /api/workdirs 的当前库取并集展示。
    """
    rows = db.execute(select(Video.dir_path).distinct().order_by(Video.dir_path)).all()
    return {"libraries": [r[0] for r in rows]}


@router.get("/{video_id}")
def get_video(video_id: int, db: Session = Depends(get_db)) -> dict:
    video = db.get(Video, video_id)
    if video is None:
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND", "message": f"video {video_id} not found",
        })
    return _item(video, db.get(VideoScore, video_id))


@router.get("/{video_id}/stream")
def stream_video(video_id: int, db: Session = Depends(get_db)):
    """播放三档自动选择（ADR-015）：direct / remux / transcode / 415。"""
    video = db.get(Video, video_id)
    if video is None:
        raise HTTPException(status_code=404, detail={
            "code": "NOT_FOUND", "message": f"video {video_id} not found",
        })
    p = Path(video.path)
    if not p.is_file():
        raise HTTPException(status_code=404, detail={
            "code": "FILE_MISSING", "message": "source file not found on disk",
        })

    # 编码缺失（旧数据/扫描期探测失败）→ 播放期再试并回写
    vcodec, acodec = video.vcodec, video.acodec
    if vcodec is None:
        probed = streamer.probe_codec(str(p))
        vcodec, acodec = probed
        video.vcodec, video.acodec = probed
        db.commit()

    mode = streamer.decide_mode(video.path, vcodec, acodec, settings.transcode_enabled)
    if mode == "unsupported":
        detail = "codec probe failed" if vcodec is None else f"codec not supported: {vcodec}/{acodec or 'none'}"
        raise HTTPException(status_code=415, detail={
            "code": "FORMAT_UNSUPPORTED",
            "message": f"format not streamable: {p.suffix} ({detail})"
                       + ("" if settings.transcode_enabled else "; transcoding disabled"),
        })

    if mode == "direct":
        return FileResponse(p, media_type=streamer.media_type_for(video.path),
                            headers=streamer.stream_mode_header(mode))

    # remux / transcode：ffmpeg → fMP4 管道（无 Range；X-Sophos-Stream-Mode 标注）
    try:
        cmd = streamer.build_ffmpeg_cmd(
            mode, str(p), ffmpeg_exe=settings.ffmpeg_exe,
            preset=settings.transcode_preset)
    except RuntimeError as exc:
        raise HTTPException(status_code=415, detail={  # noqa: B904
            "code": "FORMAT_UNSUPPORTED",
            "message": f"cannot stream: {exc}",
        })
    gen = streamer.iter_ffmpeg_pipe(cmd)
    from fastapi.responses import StreamingResponse
    return StreamingResponse(gen, media_type="video/mp4",
                             headers=streamer.stream_mode_header(mode))
