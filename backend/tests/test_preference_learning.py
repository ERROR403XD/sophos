import json
import math
from pathlib import Path

import numpy as np
import pytest

from app.services import (personalizer, preference_learning as learning,
                          preference_training, scoring_inputs)


def batch():
    generator = np.random.default_rng(42)
    features = generator.normal(0, 0.1, (12, 514))
    features[:, 512] = np.linspace(0.2, 0.8, 12)
    features[:, 513] = 0.5
    return {"features": features, "identity_ids": list(range(12)), "group_ids": list(range(12)),
            "pairs": np.array([[0, 1, 1, 1], [2, 3, 0, 0.7], [4, 5, 0.5, 0.4]]),
            "thumbs": np.array([[6, 1, 1], [7, 0, 0.7]]),
            "scores": np.array([[8, 0.2, 0.8], [9, 0.8, 1]])}


@pytest.mark.parametrize("task", ["pairs", "thumbs", "scores", "all"])
def test_shared_objective_gradient_matches_finite_differences(task):
    data = learning.validate_batch(batch())
    transformed, _ = learning.transform_fit(data["features"], 4)
    generator = np.random.default_rng(12)
    parameters = generator.normal(0, 0.1, transformed.shape[1] + 2)
    prior = 4 * (data["features"][:, 512] - 0.5)
    weights = {name: 1.0 if task in (name, "all") else 0.0 for name in learning.TASK_WEIGHTS}
    _, gradient, _ = learning.objective(parameters, transformed, prior, data, 0.3, task_weights=weights)
    differences = []
    for position in range(len(parameters)):
        plus, minus = parameters.copy(), parameters.copy()
        plus[position] += 1e-6
        minus[position] -= 1e-6
        upper = learning.objective(plus, transformed, prior, data, 0.3, task_weights=weights)[0]
        lower = learning.objective(minus, transformed, prior, data, 0.3, task_weights=weights)[0]
        differences.append((upper - lower) / 2e-6)
    np.testing.assert_allclose(gradient, differences, rtol=1e-5, atol=1e-7)


def test_thumbs_alone_changes_shared_ranking_not_only_calibration():
    features = np.zeros((4, 514))
    features[:, 0] = [-1, -0.5, 0.5, 1]
    features[:, 512] = 0.5
    data = {"features": features, "thumbs": [[0, 0, 1], [1, 0, 1], [2, 1, 1], [3, 1, 1]]}
    model = learning.fit(data, regularization=0.1)
    predictions = learning.predict(model, features)
    assert predictions[3] > predictions[2] > predictions[1] > predictions[0]
    assert model["w"][0] > 0
    assert model["training"]["final_tasks"]["thumbs"]["loss"] < math.log(2)
    assert 0.5 <= model["like_temperature"] <= 4
    assert learning.like_probability(model, features)[3] > 0.5


def test_quality_is_not_a_direct_liking_feature_and_base_prior_is_fixed():
    data = batch()
    model = learning.fit(data, regularization=1.0, steps=150)
    changed = data["features"].copy()
    changed[:, 513] = np.linspace(-1e3, 1e3, len(changed))
    np.testing.assert_array_equal(learning.predict(model, changed), learning.predict(model, data["features"]))
    assert model["w"][512] == model["base_scale"] == 4
    assert model["w"][513] == 0
    assert model["training"]["final_loss"] < model["training"]["initial_loss"]


@pytest.mark.parametrize("dimensions", [None, 4, 32])
def test_pca_compiles_to_compatible_514_dimensional_utility(dimensions):
    data = batch()
    model = learning.fit(data, pca_dim=dimensions, steps=30)
    assert model["w"].shape == model["x_mean"].shape == model["x_std"].shape == (514,)
    expected = learning.predict(model, data["features"])
    np.testing.assert_allclose([scoring_inputs.predict(model, feature) for feature in data["features"]], expected)
    if dimensions is not None:
        assert model["projection"].shape == (512, min(dimensions, 11))


def test_transform_only_uses_training_subset_and_excludes_cross_boundary_pairs():
    data = batch()
    selected = {0, 1, 2, 6}
    training = learning.subset(data, selected)
    altered = batch()
    altered["features"][8] = 1e8
    altered_training = learning.subset(altered, selected)
    first = learning.fit(training, pca_dim=2, steps=20)
    second = learning.fit(altered_training, pca_dim=2, steps=20)
    np.testing.assert_array_equal(first["x_mean"], second["x_mean"])
    np.testing.assert_array_equal(first["projection"], second["projection"])
    np.testing.assert_array_equal(first["w"], second["w"])
    assert len(training["pairs"]) == 1 and len(training["thumbs"]) == 1


def test_task_loss_and_gradient_scales_are_explicit_and_finite():
    model = learning.fit(batch(), pca_dim=4, steps=30)
    for phase in ("initial_tasks", "final_tasks"):
        for name, weight in learning.TASK_WEIGHTS.items():
            detail = model["training"][phase][name]
            assert detail["weighted_loss"] == pytest.approx(weight * detail["loss"])
            assert detail["weighted_gradient_norm"] == pytest.approx(weight * detail["gradient_norm"])
            assert math.isfinite(detail["gradient_norm"])


def test_stronger_regularization_shrinks_personal_correction():
    data = batch()
    weak = learning.fit(data, regularization=0.1, steps=300)
    strong = learning.fit(data, regularization=10, steps=300)
    assert np.linalg.norm(strong["w"][:512]) < np.linalg.norm(weak["w"][:512])


@pytest.mark.parametrize("name,value", [("scores", [[0, 8, 1]]), ("thumbs", [[0, 0.5, 1]]),
                                       ("pairs", [[0, 0, 1, 1]]), ("pairs", [[0, 99, 1, 1]]),
                                       ("thumbs", [[0.5, 1, 1]]), ("scores", [[0, 0.8, -1]])])
def test_invalid_targets_indices_and_weights_are_rejected(name, value):
    data = batch()
    data[name] = value
    with pytest.raises(ValueError):
        learning.fit(data)


def test_missing_labels_and_nonfinite_features_are_not_negative_examples():
    data = batch()
    with pytest.raises(ValueError, match="no labels"):
        learning.fit({"features": data["features"]})
    data["features"][0, 0] = np.nan
    with pytest.raises(ValueError, match="finite"):
        learning.fit(data)


def write_model(directory, model):
    target = directory / "personalizer"
    target.mkdir(parents=True, exist_ok=True)
    np.savez(target / "v1.npz", **{name: model[name] for name in (
        "w", "b", "x_mean", "x_std", "base_scale", "like_threshold", "like_temperature", "projection")})
    (target / "v1.meta.json").write_text(json.dumps({"version": "v1",
        "feature_schema": personalizer.FEATURE_SCHEMA_ID, "label_schema": learning.LABEL_SCHEMA,
        "output": "linear"}))


def test_shared_model_load_and_import_export_keep_ranking_and_like_calibration(tmp_path):
    data = batch()
    model = learning.fit(data, pca_dim=4, steps=50)
    write_model(tmp_path, model)
    loaded = personalizer._load(tmp_path, "v1")
    np.testing.assert_allclose(learning.predict(loaded, data["features"]), learning.predict(model, data["features"]))
    payload, _ = personalizer.export_version(tmp_path, "v1")
    imported = personalizer.import_version(tmp_path, payload)
    assert imported["version"] == "v2"
    restored = personalizer._load(tmp_path, "v2")
    np.testing.assert_array_equal(learning.predict(restored, data["features"]), learning.predict(loaded, data["features"]))
    np.testing.assert_array_equal(learning.like_probability(restored, data["features"]), learning.like_probability(loaded, data["features"]))


@pytest.mark.parametrize("name,value", [("like_temperature", 0), ("base_scale", -1),
                                       ("like_threshold", np.nan), ("x_std", np.zeros(514)),
                                       ("projection", np.zeros((12, 2)))])
def test_shared_model_contract_rejects_invalid_parameters(tmp_path, name, value):
    model = learning.fit(batch(), steps=5)
    model[name] = value
    write_model(tmp_path, model)
    with pytest.raises(ValueError):
        personalizer._load(tmp_path, "v1")
    payload, _ = personalizer.export_version(tmp_path, "v1")
    with pytest.raises(ValueError):
        personalizer.import_version(tmp_path, payload)


def test_cross_validation_has_no_identity_or_group_overlap():
    data = batch()
    data["group_ids"] = [index // 2 for index in range(12)]
    data["thumbs"] = np.array([[index, index % 2, 1] for index in range(12)])
    split_folds = preference_training.folds(data)
    assert len(split_folds) >= 2
    for fold in split_folds:
        manifest = fold["manifest"]
        assert not set(manifest["training_identity_ids"]) & set(manifest["validation_identity_ids"])
        assert not set(manifest["training_groups"]) & set(manifest["validation_groups"])
        assert set(manifest["training_identity_ids"]) | set(manifest["validation_identity_ids"]) == set(range(12))


def test_small_training_cv_uses_preregistered_default_without_release_claim():
    result = preference_training.select_and_fit(batch(), configurations=[{
        "regularization": 0.1, "pca_dim": None, "base_scale": 2.0}], steps=10)
    report = result["selection"]
    assert report["status"].startswith("insufficient_training_cv")
    assert report["selected_configuration"] == preference_training.DEFAULT_CONFIGURATION
    assert not report["fresh_test_used_for_selection"]
    assert not report["candidate_is_release_eligible"]


def test_hyperparameter_selection_rejects_external_holdouts():
    for role in ("validation", "regression", "fresh_test"):
        data = batch()
        data["manifest"] = {"role": role}
        with pytest.raises(ValueError, match="training partition"):
            preference_training.select_and_fit(data, steps=5)


def test_experiment_report_serializes_numpy_prediction_ties(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    from experiment_shared_preference import regression_report

    baseline = {"splits": {"group_assignments": {"1": {"group": 1}, "2": {"group": 2}}},
                "predictions": [{"pair_id": 1, "left": 1, "right": 2, "winner": 1,
                                 "personal_correct": 0, "base_correct": 1, "stratum": "near"}]}
    report = regression_report(baseline, {"candidate": {1: np.float64(0), 2: np.float64(0)}})
    assert report["candidate"]["prediction_ties"] == 1
    assert json.loads(json.dumps(report, allow_nan=False)) == report
