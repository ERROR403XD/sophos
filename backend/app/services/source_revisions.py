"""扫描与 Shadow 共用的媒体来源登记；不提交调用方事务。"""
import hashlib
import json

from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.db.models import MediaSource, SourceRevision, Video


def ensure_video_revision(session: Session, video: Video) -> SourceRevision:
    session.flush()
    session.execute(insert(MediaSource).values(
        source_type="video", legacy_video_id=video.id, location=video.path
    ).on_conflict_do_nothing(index_elements=[MediaSource.legacy_video_id]))
    source = session.execute(select(MediaSource).where(
        MediaSource.legacy_video_id == video.id)).scalar_one()
    source.location = video.path
    source.available = int(video.status != "missing")
    technical = {"fingerprint_kind": "legacy-technical-v1", "legacy_video_id": video.id,
                 **{key: getattr(video, key) for key in (
                     "size_bytes", "mtime", "duration_sec", "width", "height",
                     "vcodec", "acodec", "container")}}
    encoded = json.dumps(technical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    fingerprint = "legacy-technical-v1:" + hashlib.sha256(encoded.encode()).hexdigest()
    previous = session.execute(select(SourceRevision).where(
        SourceRevision.media_source_id == source.id,
        SourceRevision.is_current == 1)).scalar_one_or_none()
    if previous is not None and previous.fingerprint == fingerprint:
        session.flush()
        return previous
    session.execute(insert(SourceRevision).values(
        media_source_id=source.id, fingerprint=fingerprint, technical_json=encoded,
        previous_revision_id=previous.id if previous is not None else None, is_current=0
    ).on_conflict_do_nothing(index_elements=[SourceRevision.fingerprint]))
    revision = session.execute(select(SourceRevision).where(
        SourceRevision.fingerprint == fingerprint)).scalar_one()
    session.execute(update(SourceRevision).where(
        SourceRevision.media_source_id == source.id).values(is_current=0))
    revision.is_current = 1
    session.flush()
    return revision
