"""只在 training 分组内选择容量和正则，外部留出不参与拟合。"""
from __future__ import annotations

import math
from collections import Counter

import numpy as np

from app.services import preference_learning as learning, preference_protocol

CV_PROTOCOL = "bounded-preference-component-cv-v2"
LEGACY_PROTOCOL = "shared-preference-group-cv-v1"
LEGACY_DEFAULT = {"regularization": 1.0, "pca_dim": 16, "base_scale": 4.0}
LEGACY_CONFIGURATIONS = [{"regularization": regularization, "pca_dim": dimensions, "base_scale": scale}
                  for regularization in (0.1, 1.0, 10.0)
                  for dimensions in (None, 16) for scale in (2.0, 4.0)]


DEFAULT_CONFIGURATION = {"regularization": 50.0, "base_scale": 4.0, "residual_limit": 0.5}
CONFIGURATIONS = [
    {"regularization": penalty, "base_scale": scale, "residual_limit": scale * fraction,
     "task_weights": {"pairs": 1.0, "thumbs": thumbs, "scores": scores}}
    for penalty in (50.0, 10.0) for scale in (2.0, 4.0) for fraction in (0.125, 0.25)
    for thumbs, scores in ((0.5, 0.1), (0.5, 0.0), (0.0, 0.1), (0.0, 0.0))
]


def metrics(model: dict, batch: dict) -> dict:
    data = learning.validate_batch(batch)
    utilities = learning.predict(model, data["features"])
    parameters = np.array([model["like_threshold"], math.log(model["like_temperature"])])
    _, _, details = learning.objective(parameters, np.empty((len(utilities), 0)), utilities, data, 0.0)
    tasks = {name: {"count": detail["count"], "loss": detail["loss"],
                    "weight_sum": float(data[name][:, -1].sum())}
             for name, detail in details.items() if name in learning.TASK_WEIGHTS}
    decisive = data["pairs"][data["pairs"][:, 2] != 0.5]
    if len(decisive):
        margins = utilities[decisive[:, 0].astype(int)] - utilities[decisive[:, 1].astype(int)]
        correct = margins * (2 * decisive[:, 2] - 1) > 0
        tasks["pairs"].update({"decisive_count": len(decisive), "correct": int(correct.sum()),
                               "accuracy": float(correct.mean()), "prediction_ties": int((margins == 0).sum())})
    else:
        tasks["pairs"].update({"decisive_count": 0, "correct": 0, "accuracy": None, "prediction_ties": 0})
    return {"tasks": tasks, "weighted_loss": sum(
        learning.TASK_WEIGHTS[name] * (tasks[name]["loss"] or 0) for name in learning.TASK_WEIGHTS)}


def _component_folds(batch: dict, count: int) -> dict:
    """整块分派比较两端相连的组，避免跨折丢弃成对反馈。按比较数、对象数平衡。"""
    groups = batch["group_ids"]
    components = preference_protocol.Groups(groups)
    for left, right, *_ in batch["pairs"]:
        components.join(groups[int(left)], groups[int(right)])
    roots = {group: components.root(group) for group in groups}
    sizes = Counter(roots[group] for group in groups)
    pairs = Counter(roots[groups[int(row[0])]] for row in batch["pairs"])
    ordered = sorted(sizes, key=lambda root: (
        -pairs[root], -sizes[root], preference_protocol.digest([CV_PROTOCOL, preference_protocol.SEED, root])))
    loads = [[0, 0] for _ in range(count)]
    assignments = {}
    for root in ordered:
        # 仅含单张的分量按对象数分配，避免聚集到比较数略少的一折。
        index = min(range(count), key=lambda i: (loads[i][0] if pairs[root] else 0, loads[i][1]))
        assignments[root] = index
        loads[index][0] += pairs[root]
        loads[index][1] += sizes[root]
    return {group: assignments[root] for group, root in roots.items()}


def folds(batch: dict, count: int = 3, *, legacy: bool = False) -> list[dict]:
    if count < 2:
        raise ValueError("cross validation needs at least two folds")
    if len(batch["group_ids"]) != len(batch["features"]):
        raise ValueError("group count does not match training objects")
    identities = batch["identity_ids"]
    if len(set(identities)) != len(identities) or len(identities) != len(batch["features"]):
        raise ValueError("training identities must be unique and match features")
    if legacy:
        assignments = {group: int(preference_protocol.digest(
            [LEGACY_PROTOCOL, preference_protocol.SEED, group])[:16], 16) % count
            for group in batch["group_ids"]}
    else:
        assignments = _component_folds(batch, count)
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


def _calibrate(margins: np.ndarray) -> dict:
    """用训练折外的胜者减败者效用差拟合单一正温度，保留排序及交换对称性。"""
    temperature = 1.0
    if len(margins) >= 20 and np.any(margins):
        lower, upper = 0.25, 2.0
        for _ in range(40):
            scale = (lower + upper) / 2
            if margins @ learning.sigmoid(-scale * margins) > 0:
                lower = scale
            else:
                upper = scale
        temperature = 2 / (lower + upper)

    def summary(scale):
        return {"log_loss": float(np.logaddexp(0, -margins / scale).mean()),
                "brier": float(np.square(learning.sigmoid(-margins / scale)).mean())}

    return {"source": "training_out_of_fold", "pairs": len(margins), "temperature": temperature,
            "before": summary(1) if len(margins) else None,
            "after": summary(temperature) if len(margins) else None}


def select_and_fit(training: dict, *, configurations: list[dict] | None = None,
                   steps: int = 600, legacy: bool = False) -> dict:
    training = learning.validate_batch(training)
    if training.get("manifest", {}).get("role", "training") != "training":
        raise ValueError("hyperparameter selection only accepts the training partition")
    manifest = training.get("manifest", {})
    for key in ("identity_ids", "group_ids"):
        if key in manifest and list(manifest[key]) != list(training[key]):
            raise ValueError("training partition does not match manifest")
    if configurations is not None:
        candidates = configurations
    elif legacy:
        candidates = LEGACY_CONFIGURATIONS
    else:
        # 缺少某类反馈时省去该任务的消融重复项，保留默认权重。
        candidates = [config for config in CONFIGURATIONS if all(
            len(training[name]) or config["task_weights"][name] == weight
            for name, weight in learning.TASK_WEIGHTS.items())]
    if not candidates:
        raise ValueError("no candidate configurations")
    split_folds = folds(training, legacy=legacy)
    reports = []
    margins = []
    for configuration in candidates:
        if not legacy:
            configuration = {**DEFAULT_CONFIGURATION, **configuration}
            if configuration["residual_limit"] is None:
                raise ValueError("bounded training requires a residual limit")
        evaluations = []
        held_out = []
        for fold in split_folds:
            model = learning.fit(fold["training"], **configuration, steps=steps)
            validation = fold["validation"]
            evaluations.append({"fold": fold["index"], **metrics(model, validation)})
            if not legacy:
                values = learning.predict(model, validation["features"])
                for left, right, target, _ in validation["pairs"]:
                    if target in (0, 1):
                        held_out.append((values[int(left)] - values[int(right)]) * (2 * target - 1))
        margins.append(np.asarray(held_out))
        tasks = {}
        for name in learning.TASK_WEIGHTS:
            measured = [evaluation["tasks"][name] for evaluation in evaluations
                        if evaluation["tasks"][name]["count"]]
            weight_sum = sum(measurement["weight_sum"] for measurement in measured)
            tasks[name] = {"count": sum(measurement["count"] for measurement in measured),
                           "loss": sum(measurement["loss"] * measurement["weight_sum"]
                                       for measurement in measured) / weight_sum if weight_sum else None}
        score = tasks["pairs"]["loss"]
        if legacy and evaluations:
            score = sum(weight * (tasks[name]["loss"] or 0) for name, weight in learning.TASK_WEIGHTS.items())
        reports.append({"configuration": configuration, "score": score, "tasks": tasks,
                        "folds": evaluations})
    evidence_sufficient = (len(split_folds) >= 2
                           and sum(task["count"] for task in reports[0]["tasks"].values()) >= 12
                           and reports[0]["tasks"]["pairs"]["count"] >= 6)
    if not legacy:
        decisive = [row["tasks"]["pairs"]["decisive_count"] for row in reports[0]["folds"]]
        evidence_sufficient = (evidence_sufficient and sum(decisive) >= 6
                               and sum(n > 0 for n in decisive) >= 2)
    selected_margins = np.empty(0)
    if evidence_sufficient:
        index = min(range(len(reports)), key=lambda i: reports[i]["score"])
        selected = reports[index]["configuration"]
        selected_margins = margins[index]
        status = "training_cv_selected_development_candidate"
    else:
        selected = dict(LEGACY_DEFAULT if legacy else DEFAULT_CONFIGURATION)
        if len(training["features"]) < 2:
            selected["pca_dim"] = None
        status = "insufficient_training_cv_using_preregistered_default"
    final_model = learning.fit(training, **selected, steps=steps)
    report = {"protocol": LEGACY_PROTOCOL if legacy else CV_PROTOCOL, "seed": preference_protocol.SEED, "status": status,
              "selected_configuration": selected, "candidates": reports,
              "fold_manifests": [fold["manifest"] for fold in split_folds],
              "selection_metrics": dict(learning.TASK_WEIGHTS) if legacy else {"pairs": 1.0},
              "external_validation_used_for_selection": False,
              "fresh_test_used_for_selection": False, "candidate_is_release_eligible": False,
              "training_counts": {name: len(training[name]) for name in learning.TASK_WEIGHTS}}
    if not legacy:
        calibration = _calibrate(selected_margins)
        final_model["pair_temperature"] = calibration["temperature"]
        report["calibration"] = calibration
    return {"model": final_model, "selection": report}
