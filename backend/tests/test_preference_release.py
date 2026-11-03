from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

from app.services import model_files, preference_protocol, preference_release as release


def cohort(count=120):
    bases = [value for index in range(count)
             for value in ((50, 55) if index % 2 else (40, 60))]
    return {"features": np.zeros((count * 2, 514)), "identity_ids": list(range(count * 2)),
            "group_ids": list(range(count * 2)), "base_scores": bases,
            "pairs": np.asarray([[index * 2, index * 2 + 1, 1, 1] for index in range(count)]),
            "thumbs": np.empty((0, 3)), "scores": np.empty((0, 3))}


def test_release_requires_simultaneous_superiority_to_both_baselines():
    data = cohort()
    predictions = -np.asarray(data["base_scores"])
    result = release.evaluate(data, predictions, None)
    assert result["decision"] == "ready"
    assert result["structure"]["near"]["pairs"] == 60
    assert result["structure"]["far"]["pairs"] == 60
    assert result["comparisons"]["active"]["overall"]["confidence"] == release.CONFIDENCE
    assert release.evaluate(data, predictions, predictions)["decision"] == "keep_current"


@pytest.mark.parametrize("count", [0, 20, 99, 301])
def test_release_rejects_cohort_size_outside_preregistered_limits(count):
    data = cohort(count)
    data["pairs"] = data["pairs"].reshape(-1, 4)
    assert not release.eligibility(data)["eligible"]


def test_release_rejects_giant_connected_component_and_missing_stratum():
    data = cohort()
    data["group_ids"] = [0] * len(data["identity_ids"])
    assert "insufficient_overall_independent_groups" in release.eligibility(data)["reasons"]
    data = cohort()
    data["base_scores"] = [40, 60] * 120
    assert "insufficient_near_pairs" in release.eligibility(data)["reasons"]


def test_release_rejects_stratum_regression_even_when_overall_is_better():
    data = cohort()
    data["base_scores"] = [value for index in range(120)
                           for value in ((55, 50) if index < 25 else (40, 60))]
    result = release.evaluate(data, -np.asarray(data["base_scores"]), None)
    assert result["accuracy"]["candidate"] > result["accuracy"]["base"]
    assert result["decision"] == "keep_current"
    assert "base_near_improvement_unproven" in result["reasons"]


@pytest.mark.parametrize("broken", ["missing_base", "nan_base", "nan_prediction", "partial_prediction",
                                  "bad_target", "duplicate_identity", "missing_group"])
def test_release_refuses_incomplete_or_invalid_inputs(broken):
    data = cohort()
    predictions = -np.asarray(data["base_scores"], dtype=float)
    if broken == "missing_base":
        data.pop("base_scores")
    elif broken == "nan_base":
        data["base_scores"][0] = float("nan")
    elif broken == "nan_prediction":
        predictions[0] = np.nan
    elif broken == "partial_prediction":
        predictions = predictions[:-1]
    elif broken == "bad_target":
        data["pairs"][0, 2] = 2
    elif broken == "duplicate_identity":
        data["identity_ids"][0] = data["identity_ids"][1]
    else:
        data["group_ids"].pop()
    with pytest.raises(ValueError):
        release.pair_rows(data, predictions)


def test_prediction_ties_never_count_as_wins_and_answer_ties_are_not_primary_pairs():
    data = cohort()
    data["pairs"] = data["pairs"].astype(float)
    data["pairs"][0, 2] = 0.5
    data["pairs"][1, 2] = 0
    rows, _ = release.pair_rows(data, np.ones(240))
    assert len(rows) == 119
    assert sum(row["personal_correct"] for row in rows) == 0


def test_explicit_confidence_keeps_default_protocol_semantics():
    data = cohort()
    rows, groups = release.pair_rows(data, -np.asarray(data["base_scores"]))
    default = preference_protocol.paired_comparison(rows, groups)
    explicit = preference_protocol.paired_comparison(rows, groups, confidence=0.95)
    explicit.pop("confidence")
    assert explicit == default
    for confidence in (0, 1, -1, np.nan):
        with pytest.raises(ValueError):
            preference_protocol.paired_comparison(rows, groups, confidence=confidence)


def test_model_versions_are_exclusive_even_with_concurrent_preferred_imports(tmp_path):
    def write(index):
        return model_files.write_version(tmp_path, {"value": np.asarray(index)},
                                         {"value": index}, preferred="v1")

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(write, range(24)))
    assert len({result["version"] for result in results}) == 24
    for result in results:
        path = tmp_path / "personalizer" / f"{result['version']}.npz"
        with np.load(path) as archive:
            assert archive["value"] == result["value"]
    assert not list((tmp_path / "personalizer").glob(".pending-*"))


def test_invalid_metadata_does_not_publish_and_existing_models_do_not_change(tmp_path):
    result = model_files.write_version(tmp_path, {"value": np.asarray(1)}, {})
    path = tmp_path / "personalizer" / f"{result['version']}.npz"
    original = path.read_bytes()
    with pytest.raises(ValueError):
        model_files.write_version(tmp_path, {"value": np.asarray(2)}, {"bad": float("nan")})
    assert path.read_bytes() == original
    assert len(list(path.parent.iterdir())) == 2
