import numpy as np

from app.services.scorer import (
    IMAGENET_MEAN,
    IMAGENET_STD,
    preprocess_bgr_crop,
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
