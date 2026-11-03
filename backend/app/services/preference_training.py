"""只在 training 分组内选择容量和正则，外部留出不参与拟合。"""
from __future__ import annotations

import math

import numpy as np

from app.services import preference_learning as learning, preference_protocol

CV_PROTOCOL = "shared-preference-group-cv-v1"
DEFAULT_CONFIGURATION = {"regularization": 1.0, "pca_dim": 16, "base_scale": 4.0}
CONFIGURATIONS = [{"regularization": regularization, "pca_dim": dimensions, "base_scale": scale}
                  for regularization in (0.1, 1.0, 10.0)
                  for dimensions in (None, 16) for scale in (2.0, 4.0)]


def metrics(model: dict, batch: dict) -> dict:
    data = learning.validate_batch(batch)
    standardized = np.clip((data["features"] - model["x_mean"]) / model["x_std"], -10, 10)
    parameters = np.r_[model["w"], model["like_threshold"], math.log(model["like_temperature"])]
    _, _, details = learning.objective(parameters, standardized,
        np.full(len(standardized), model["b"]), data, 0.0)
    tasks = {name: {"count": detail["count"], "loss": detail["loss"],
                    "weight_sum": float(data[name][:, -1].sum())}
             for name, detail in details.items() if name in learning.TASK_WEIGHTS}
    utilities = learning.predict(model, data["features"])
    decisive = data["pairs"][data["pairs"][:, 2] != 0.5]
    if len(decisive):
        margins = utilities[decisive[:, 0].astype(int)] - utilities[decisive[:, 1].astype(int)]
        correct = (margins > 0) == (decisive[:, 2] == 1)
        tasks["pairs"].update({"decisive_count": len(decisive), "correct": int(correct.sum()),
                               "accuracy": float(correct.mean()), "prediction_ties": int((margins == 0).sum())})
    else:
        tasks["pairs"].update({"decisive_count": 0, "correct": 0, "accuracy": None, "prediction_ties": 0})
    return {"tasks": tasks, "weighted_loss": sum(
        learning.TASK_WEIGHTS[name] * (tasks[name]["loss"] or 0) for name in learning.TASK_WEIGHTS)}


def folds(batch: dict, count: int = 3) -> list[dict]:
    if count < 2:
        raise ValueError("cross validation needs at least two folds")
    if len(batch["group_ids"]) != len(batch["features"]):
        raise ValueError("group count does not match training objects")
    assignments = {group: int(preference_protocol.digest(
        [CV_PROTOCOL, preference_protocol.SEED, group])[:16], 16) % count
        for group in batch["group_ids"]}
    result = []
    for fold_index in range(count):
        validation = {index for index, group in enumerate(batch["group_ids"])
                      if assignments[group] == fold_index}
        training = set(range(len(batch["features"]))) - validation
        if not training or not validation:
            continue
        train_batch, validation_batch = learning.subset(batch, training), learning.subset(batch, validation)
        if (not any(len(train_batch[name]) for name in learning.TASK_WEIGHTS)
                or not any(len(validation_batch[name]) for name in learning.TASK_WEIGHTS)
                or len(train_batch["features"]) < 2):
            continue
        result.append({"index": fold_index, "training": train_batch, "validation": validation_batch,
                       "manifest": {"training_identity_ids": train_batch["identity_ids"],
                                    "validation_identity_ids": validation_batch["identity_ids"],
                                    "training_groups": sorted(set(train_batch["group_ids"])),
                                    "validation_groups": sorted(set(validation_batch["group_ids"]))}})
    return result


def select_and_fit(training: dict, *, configurations: list[dict] | None = None,
                   steps: int = 600) -> dict:
    training = learning.validate_batch(training)
    if training.get("manifest", {}).get("role", "training") != "training":
        raise ValueError("hyperparameter selection only accepts the training partition")
    candidates = CONFIGURATIONS if configurations is None else configurations
    if not candidates:
        raise ValueError("no candidate configurations")
    split_folds = folds(training)
    reports = []
    for configuration in candidates:
        evaluations = []
        for fold in split_folds:
            model = learning.fit(fold["training"], **configuration, steps=steps)
            evaluations.append({"fold": fold["index"], **metrics(model, fold["validation"])})
        tasks = {}
        for name in learning.TASK_WEIGHTS:
            measured = [evaluation["tasks"][name] for evaluation in evaluations
                        if evaluation["tasks"][name]["count"]]
            weight_sum = sum(measurement["weight_sum"] for measurement in measured)
            tasks[name] = {"count": sum(measurement["count"] for measurement in measured),
                           "loss": sum(measurement["loss"] * measurement["weight_sum"]
                                       for measurement in measured) / weight_sum if weight_sum else None}
        score = (sum(learning.TASK_WEIGHTS[name] * (tasks[name]["loss"] or 0)
                     for name in learning.TASK_WEIGHTS) if evaluations else None)
        reports.append({"configuration": configuration, "score": score, "tasks": tasks,
                        "folds": evaluations})
    evidence_sufficient = (len(split_folds) >= 2
                           and sum(report["tasks"][name]["count"] for name in learning.TASK_WEIGHTS
                                   for report in reports[:1]) >= 12
                           and reports[0]["tasks"]["pairs"]["count"] >= 6)
    if evidence_sufficient:
        selected = min(reports, key=lambda report: report["score"])["configuration"]
        status = "training_cv_selected_development_candidate"
    else:
        selected = {**DEFAULT_CONFIGURATION}
        if len(training["features"]) < 2:
            selected["pca_dim"] = None
        status = "insufficient_training_cv_using_preregistered_default"
    final_model = learning.fit(training, **selected, steps=steps)
    report = {"protocol": CV_PROTOCOL, "seed": preference_protocol.SEED, "status": status,
              "selected_configuration": selected, "candidates": reports,
              "fold_manifests": [fold["manifest"] for fold in split_folds],
              "selection_metrics": dict(learning.TASK_WEIGHTS),
              "external_validation_used_for_selection": False,
              "fresh_test_used_for_selection": False, "candidate_is_release_eligible": False,
              "training_counts": {name: len(training[name]) for name in learning.TASK_WEIGHTS}}
    return {"model": final_model, "selection": report}
