import numpy as np
import pytest

from app.services import observation_experiments as experiments
from app.services.frozen_features import dino_preprocess, learning_input


def _observation(index, values):
    return {"observation_id": str(index), "timestamp_sec": float(index),
            "pixel_hash": f"pixels-{index}", "feature": np.asarray(values)}


def test_single_observation_preserves_exact_values_and_source():
    values = np.random.default_rng(2).normal(size=512).astype(np.float32)
    result = experiments.aggregate([_observation(4, values)])
    np.testing.assert_array_equal(result["feature"], values)
    assert result["method"] == "single_frame" and result["timestamps"] == [4.0]


def test_median_resists_outlier_without_counting_duplicate_pixels():
    observations = [_observation(1, [1, 2]), _observation(2, [1.1, 1.9]), _observation(3, [80, -90])]
    observations.extend([_observation(3, [80, -90])] * 8)
    result = experiments.aggregate(observations)
    np.testing.assert_array_equal(result["feature"], [1.1, 1.9])
    assert result["count"] == 3 and result["duplicates"] == 8


def test_exposure_stratifies_only_by_training_identification_features():
    training = np.eye(512)[:3]
    assert experiments.person_exposure(training[0], training)["stratum"] == "seen_person_proxy"
    assert experiments.person_exposure(np.eye(512)[7], training)["stratum"] == "unseen_person_proxy"


def test_video_dedup_prevents_chain_merge_and_preserves_topk_definition():
    vectors = []
    for angle in (0, 30, 60):
        vector = np.zeros(512)
        vector[:2] = [np.cos(np.deg2rad(angle)), np.sin(np.deg2rad(angle))]
        vectors.append(vector)
    rows = [{"identity_id": index + 1, "embedding": vector, "score": 90 - index * 10}
            for index, vector in enumerate(vectors)]
    raw = experiments.video_topk(rows)
    deduplicated = experiments.video_topk(rows, deduplicate=True)
    assert raw["score"] == 80
    assert deduplicated["groups"] == [[1, 2], [3]]
    assert deduplicated["selected_identity_ids"] == [1, 3]
    assert deduplicated["score"] == 80
    assert experiments.video_topk(rows[:1], deduplicate=True)["score"] == 90


def test_unrated_pool_is_not_filled_with_negative_labels():
    identifiers = list(range(30))
    result = experiments.heldout_ranking_metrics(identifiers, {0: 1}, set(identifiers), independent_groups=30)
    assert result["status"] == "not_estimable" and result["missing_labels"] == 29
    assert result["ndcg"] is None and result["topk_like_rate"] is None
    labels = {identifier: int(identifier < 10) for identifier in identifiers}
    assert experiments.heldout_ranking_metrics(identifiers, labels, set(identifiers), independent_groups=30)["ndcg"] == 1
    with pytest.raises(ValueError, match="complete"):
        experiments.heldout_ranking_metrics(identifiers[:-1], labels, set(identifiers))


def test_dino_preprocessing_and_zero_padding_have_explicit_dimensions():
    image = np.zeros((90, 160, 3), dtype=np.uint8)
    image[:, :, 2] = 255
    for name in ("dinov2-small", "dinov3-vits16"):
        tensor = dino_preprocess(image, name)
        assert tensor.shape == (1, 3, 224, 224) and tensor.dtype == np.float32
        assert tensor[0, 0, 0, 0] > 0 and tensor[0, 2, 0, 0] < 0
    feature = np.arange(384, dtype=np.float32)
    values = learning_input(feature, 75)
    np.testing.assert_array_equal(values[:384], feature)
    assert not values[384:512].any() and values[512] == .75 and values[513] == 0
    weights = np.random.default_rng(17).normal(size=514)
    assert np.isclose(values @ weights, feature @ weights[:384] + .75 * weights[512])
