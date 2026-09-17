"""视频列表 / 详情 / Range 流式播放（M2；R1 三档 ADR-015；R4 stream_url 契约 + 错误码分类 ADR-020）。

分数字段由 M4 的 aggregator 填充；当前 LEFT JOIN video_score 返回 null。

R4（ADR-020）：
- 列表/详情返回 stream_url（后端是 stream endpoint 的唯一真源，前端不再自行拼接）；
- 404 分型：VIDEO_NOT_FOUND（库中无此 id）/ SOURCE_NOT_FOUND（源文件已不存在）；
- ffmpeg 未安装 → FFMPEG_NOT_FOUND（500）；remux/transcode 起播即失败 →
  STREAM_FAILED / TRANSCODE_FAILED（500，带 stderr 尾部）；流中途失败记录完整
  上下文日志（video_id/source/mode/cmd/return_code/stderr tail）。
"""
import logging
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

log = logging.getLogger("sophos.videos")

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
        # R4(ADR-020)：stream URL 由后端统一下发（前端不自行拼接）
        "stream_url": f"/api/videos/{video.id}/stream",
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
            "code": "VIDEO_NOT_FOUND", "message": f"video {video_id} not found",
        })
    return _item(video, db.get(VideoScore, video_id))


@router.get("/{video_id}/stream")
def stream_video(video_id: int, db: Session = Depends(get_db)):
    """播放三档自动选择（ADR-015）；R4 错误分型 + 起播预检（ADR-020）。"""
    video = db.get(Video, video_id)
    if video is None:
        raise HTTPException(status_code=404, detail={
            "code": "VIDEO_NOT_FOUND", "message": f"video {video_id} not found",
        })
    p = Path(video.path)
    if not p.is_file():
        raise HTTPException(status_code=404, detail={
            "code": "SOURCE_NOT_FOUND",
            "message": "source video file no longer exists",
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
        # ffmpeg 可执行文件缺失：服务端配置问题（R4：不再是 415/404 语义）
        raise HTTPException(status_code=500, detail={  # noqa: B904
            "code": "FFMPEG_NOT_FOUND",
            "message": f"cannot stream: {exc}",
        })

    fail_code = "TRANSCODE_FAILED" if mode == "transcode" else "STREAM_FAILED"
    gen = streamer.iter_ffmpeg_pipe(cmd, mode)
    try:
        first = next(gen, None)  # 起播预检：首块产出前失败 → 可转真实 HTTP 错误
    except streamer.StreamFailure as exc:
        log.error("stream start failed: video_id=%s source=%s mode=%s "
                  "return_code=%s stderr_tail=%s cmd=%s",
                  video_id, video.path, mode, exc.return_code,
                  exc.stderr_tail.strip().replace("\n", " | "), cmd)
        raise HTTPException(status_code=500, detail={  # noqa: B904
            "code": fail_code,
            "message": f"{mode} failed: {exc.stderr_tail.strip()[-300:] or exc}",
        })

    def _chained():
        try:
            yield first
            yield from gen
        except streamer.StreamFailure as exc:
            # 响应头已发出（200），无法改状态码：记录完整上下文供定位
            log.error("stream interrupted: video_id=%s source=%s mode=%s "
                      "return_code=%s stderr_tail=%s cmd=%s",
                      video_id, video.path, mode, exc.return_code,
                      exc.stderr_tail.strip().replace("\n", " | "), cmd)
            raise

    from fastapi.responses import StreamingResponse
    return StreamingResponse(_chained(), media_type="video/mp4",
                             headers=streamer.stream_mode_header(mode))
