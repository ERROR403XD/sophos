import numpy as np
import cv2
import pytest

from app.services.scorer import (
    IMAGENET_MEAN,
    IMAGENET_STD,
    preprocess_bgr_crop,
    preprocess_scoring_crop,
    scoring_crop,
)


def test_scut_preprocess_contract():
    image = np.zeros((300, 200, 3), dtype=np.uint8)
    image[100:200, 60:140] = 255

    blob = preprocess_bgr_crop(image, (60, 100, 140, 200))

    assert blob.shape == (1, 3, 224, 224)
    assert blob.dtype == np.float32
    assert np.isfinite(blob).all()
    black = (0.0 - IMAGENET_MEAN) / IMAGENET_STD
    white = (1.0 - IMAGENET_MEAN) / IMAGENET_STD
    for channel in range(3):
        assert blob[0, channel].min() == black[channel]
        assert blob[0, channel].max() == white[channel]


@pytest.mark.parametrize("bbox", [(60.8, 90.7, 140.6, 210.4), (-15, -9, 65, 81),
                                 (140, 220, 260, 330), (0, 0, 200, 300)])
def test_preprocess_preserves_original_rounding_and_pixels(bbox):
    image = np.random.default_rng(20261023).integers(0, 256, (300, 200, 3), dtype=np.uint8)
    left, top, right, bottom = bbox
    margin_x, margin_y = (right - left) * .25 / 2, (bottom - top) * .25 / 2
    region = (max(0, int(left - margin_x)), max(0, int(top - margin_y)),
              min(200, int(right + margin_x)), min(300, int(bottom + margin_y)))
    reference = image[region[1]:region[3], region[0]:region[2]]
    height, width = reference.shape[:2]
    scale = 256.0 / min(height, width)
    reference = cv2.resize(reference, (max(224, int(round(width * scale))),
                                       max(224, int(round(height * scale)))))
    height, width = reference.shape[:2]
    left, top = (width - 224) // 2, (height - 224) // 2
    reference = reference[top:top + 224, left:left + 224]
    reference = reference[:, :, ::-1].astype(np.float32) / 255.0
    reference = ((reference - IMAGENET_MEAN) / IMAGENET_STD).transpose(2, 0, 1)[None].copy()
    pixels, actual_region = scoring_crop(image, bbox)
    assert actual_region == region
    np.testing.assert_array_equal(preprocess_bgr_crop(image, bbox), reference)
    np.testing.assert_array_equal(preprocess_scoring_crop(pixels), reference)


def test_lossless_crop_reloads_same_tensor_and_real_model_outputs(db):
    from app.config import settings
    from app.db.models import Face, FaceIdentity, Video
    from app.services import feature_cache, scoring_crops
    from app.services.scorer import BaseScorer

    video = Video(path="/synthetic.mp4", filename="synthetic.mp4", dir_path="/")
    db.add(video)
    db.flush()
    identity = FaceIdentity(video_id=video.id, n_samples=1)
    db.add(identity)
    db.flush()
    face = Face(video_id=video.id, identity_id=identity.id, timestamp_sec=1.25,
                bbox_x1=30.3, bbox_y1=40.7, bbox_x2=96.4, bbox_y2=139.2)
    db.add(face)
    db.flush()
    identity.rep_face_id = face.id
    image = np.random.default_rng(37).integers(0, 256, (180, 160, 3), dtype=np.uint8)
    crop = scoring_crops.capture(db, identity, face, image)
    db.commit()
    loaded = scoring_crops.load(crop)
    bbox = (face.bbox_x1, face.bbox_y1, face.bbox_x2, face.bbox_y2)
    original = preprocess_bgr_crop(image, bbox)
    np.testing.assert_array_equal(preprocess_scoring_crop(loaded), original)
    base = BaseScorer(settings.final_models_dir() / "beauty_scut.onnx", providers=["CPUExecutionProvider"])
    features = feature_cache.PenultimateScorer(
        settings.final_models_dir() / "beauty_scut_penultimate512.onnx", providers=["CPUExecutionProvider"])
    expected_score = float(base.session.run(None, {base.input_name: original})[0].reshape(-1)[0])
    assert base.score_raw(image, bbox) == expected_score
    actual_score = float(base.session.run(None, {base.input_name: preprocess_scoring_crop(loaded)})[0].reshape(-1)[0])
    assert actual_score == expected_score
    expected_feature = features.session.run(None, {features.input_name: original})[0].reshape(-1)
    np.testing.assert_array_equal(features.feature(loaded), expected_feature)
    assert feature_cache.model_hash() != feature_cache.model_hash(settings.final_models_dir() / "beauty_scut.onnx")


@pytest.mark.parametrize("raw", [np.nan, np.inf, -np.inf])
def test_nonfinite_base_score_is_missing_not_clamped(monkeypatch, raw):
    from types import SimpleNamespace
    from app.services.scorer import BaseScorer, score_samples

    scorer = BaseScorer.__new__(BaseScorer)
    scorer.session = SimpleNamespace(run=lambda *args: [np.asarray([raw])])
    scorer.input_name = "image"
    image = np.zeros((64, 64, 3), dtype=np.uint8)
    sample = SimpleNamespace(bbox=(0, 0, 64, 64), base_score=95)
    with pytest.raises(ValueError, match="non-finite"):
        scorer.score_raw(image, sample.bbox)
    monkeypatch.setattr(scorer, "score_raw", lambda *args: raw)
    with pytest.raises(ValueError, match="non-finite"):
        scorer.score(image, sample.bbox)
    monkeypatch.setattr(scorer, "score", lambda *args: raw)
    score_samples(scorer, image, [sample])
    assert sample.base_score is None


@pytest.mark.parametrize("value", [np.nan, np.inf, -np.inf, 0.0])
def test_invalid_embedding_cannot_reach_clustering(value):
    from app.services.clustering import cluster_embeddings
    from app.services.face_engine import _unit_embedding

    vector = np.full(512, value, dtype=np.float32)
    with pytest.raises(ValueError):
        _unit_embedding(vector)
    with pytest.raises(ValueError):
        cluster_embeddings(vector[None, :])
