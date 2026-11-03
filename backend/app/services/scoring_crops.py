"""独立、无损、可追溯的评分观察；不读取展示缩略图。"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

import cv2
import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import Face, FaceIdentity, ScoringCrop
from app.services.scorer import CROP_VERSION, scoring_crop


def serialize(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: object) -> str:
    return hashlib.sha256(serialize(value).encode()).hexdigest()


def object_revision(identity: FaceIdentity, face: Face) -> str:
    return digest({"identity": identity.id, "identity_created": identity.created_at,
                   "video": identity.video_id, "face": face.id,
                   "face_created": face.created_at, "face_video": face.video_id,
                   "face_identity": face.identity_id,
                   "timestamp": float(face.timestamp_sec) if face.timestamp_sec is not None else None,
                   "bbox": [float(value) if value is not None else None for value in
                            (face.bbox_x1, face.bbox_y1, face.bbox_x2, face.bbox_y2)]})


def pixel_hash(image: np.ndarray) -> str:
    return hashlib.sha256(serialize({"shape": image.shape, "dtype": str(image.dtype)}).encode()
                          + image.tobytes()).hexdigest()


def crop_path(crop: ScoringCrop) -> Path:
    if len(crop.file_hash) != 64 or any(value not in "0123456789abcdef" for value in crop.file_hash):
        raise ValueError("invalid scoring crop hash")
    return settings.data_dir / "scoring-crops" / crop.file_hash[:2] / f"{crop.file_hash}.png"


def load(crop: ScoringCrop) -> np.ndarray:
    data = crop_path(crop).read_bytes()
    if hashlib.sha256(data).hexdigest() != crop.file_hash:
        raise ValueError("scoring crop file hash mismatch")
    image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None or pixel_hash(image) != crop.pixel_hash:
        raise ValueError("scoring crop pixel hash mismatch")
    return image


def capture(session: Session, identity: FaceIdentity, face: Face,
            frame: np.ndarray, *, source_kind: str = "decoded-source-frame-v1") -> ScoringCrop:
    if face.identity_id != identity.id or face.video_id != identity.video_id:
        raise ValueError("scoring crop object ownership mismatch")
    bbox = (face.bbox_x1, face.bbox_y1, face.bbox_x2, face.bbox_y2)
    if any(value is None for value in bbox):
        raise ValueError("scoring crop bbox missing")
    pixels, region = scoring_crop(frame, bbox)
    if pixels.dtype != np.uint8:
        raise ValueError("scoring crop requires uint8 BGR source pixels")
    succeeded, encoded = cv2.imencode(".png", pixels)
    if not succeeded:
        raise ValueError("scoring crop encoding failed")
    data = encoded.tobytes()
    revision = object_revision(identity, face)
    pixel_digest = pixel_hash(pixels)
    existing = session.execute(select(ScoringCrop).where(
        ScoringCrop.object_revision == revision, ScoringCrop.pixel_hash == pixel_digest,
        ScoringCrop.source_kind == source_kind)).scalars().first()
    crop = existing or ScoringCrop(
        identity_id=identity.id, face_id=face.id, video_id=identity.video_id,
        object_revision=revision, source_kind=source_kind, crop_version=CROP_VERSION,
        source_metadata=serialize({"frame_width": frame.shape[1], "frame_height": frame.shape[0],
                                   "region": region, "bbox": bbox,
                                   "timestamp_sec": face.timestamp_sec}),
        pixel_hash=pixel_digest, file_hash=hashlib.sha256(data).hexdigest())
    path = crop_path(crop)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
        if not np.array_equal(load(crop), pixels):
            raise ValueError("scoring crop lossless verification failed")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    if existing is None:
        session.add(crop)
        session.flush()
    return crop


def descriptor(identity: FaceIdentity, face: Face | None,
               crop: ScoringCrop | None) -> dict:
    if face is None or face.identity_id != identity.id or face.video_id != identity.video_id:
        return {"identity_id": identity.id, "missing": "representative_face_missing"}
    revision = object_revision(identity, face)
    if crop is None or crop.object_revision != revision or crop.crop_version != CROP_VERSION:
        return {"identity_id": identity.id, "object_revision": revision, "missing": "scoring_crop_missing"}
    return {"identity_id": identity.id, "crop_id": crop.id, "object_revision": revision,
            "pixel_hash": crop.pixel_hash, "file_hash": crop.file_hash,
            "source_kind": crop.source_kind, "crop_version": crop.crop_version,
            "source_metadata": crop.source_metadata}


def manifest(session: Session, identity_ids=None) -> list[dict]:
    query = select(FaceIdentity, Face).outerjoin(Face, Face.id == FaceIdentity.rep_face_id)
    crop_query = select(ScoringCrop).order_by(ScoringCrop.id)
    if identity_ids is not None:
        identifiers = sorted(set(identity_ids))
        query = query.where(FaceIdentity.id.in_(identifiers))
        crop_query = crop_query.where(ScoringCrop.identity_id.in_(identifiers))
    crops = {(crop.identity_id, crop.face_id, crop.object_revision): crop
             for crop in session.execute(crop_query).scalars()}
    result = []
    for identity, face in session.execute(query.order_by(FaceIdentity.id).execution_options(populate_existing=True)):
        crop = crops.get((identity.id, face.id, object_revision(identity, face))) if face else None
        result.append(descriptor(identity, face, crop))
    return result
