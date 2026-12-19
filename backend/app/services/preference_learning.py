"""训练侧变换与共享 utility：基础先验、排序、喜恶及弱数字辅助。"""
from __future__ import annotations

import math

import numpy as np

from app.services import scoring_inputs

LABEL_SCHEMA = "shared-preference-v3"
BOUNDED_SCHEMA = "bounded-preference-v4"
SHARED_SCHEMAS = (LABEL_SCHEMA, BOUNDED_SCHEMA)
SHARED_ARRAYS = ("w", "b", "x_mean", "x_std", "projection", "base_scale", "like_threshold", "like_temperature")
BOUNDED_ARRAYS = SHARED_ARRAYS + ("residual_limit", "pair_temperature")
FEATURE_DIM = 514
EMBEDDING_DIM = 512
TASK_WEIGHTS = {"pairs": 1.0, "thumbs": 0.5, "scores": 0.1}


def sigmoid(values: np.ndarray) -> np.ndarray:
    return np.exp(-np.logaddexp(0.0, -np.asarray(values, dtype=np.float64)))


def validate_batch(batch: dict, *, allow_empty: bool = False) -> dict:
    features = np.asarray(batch["features"], dtype=np.float64)
    if (features.ndim != 2 or features.shape[1] != FEATURE_DIM or (not len(features) and not allow_empty)
            or not np.isfinite(features).all()):
        raise ValueError("training features must be finite N x 514")
    if np.any(features[:, EMBEDDING_DIM] < 0) or np.any(features[:, EMBEDDING_DIM] > 1):
        raise ValueError("base prior inputs must be normalized to [0, 1]")
    result = {**batch, "features": features}
    for name, columns in (("pairs", 4), ("thumbs", 3), ("scores", 3)):
        samples = np.asarray(batch.get(name, []), dtype=np.float64)
        if not samples.size:
            samples = np.empty((0, columns), dtype=np.float64)
        if samples.ndim != 2 or samples.shape[1] != columns or not np.isfinite(samples).all():
            raise ValueError(f"invalid {name} samples")
        indices = samples[:, :2] if name == "pairs" else samples[:, :1]
        if (np.any(indices != np.floor(indices)) or np.any(indices < 0)
                or np.any(indices >= len(features)) or np.any(samples[:, -1] <= 0)):
            raise ValueError(f"invalid {name} indices or weights")
        targets = samples[:, -2]
        if np.any(targets < 0) or np.any(targets > 1):
            raise ValueError(f"{name} targets must be normalized to [0, 1]")
        if name == "thumbs" and np.any((targets != 0) & (targets != 1)):
            raise ValueError("thumbs targets must be binary")
        if name == "pairs" and np.any(samples[:, 0] == samples[:, 1]):
            raise ValueError("self comparisons are invalid")
        result[name] = samples
    if not allow_empty and not any(len(result[name]) for name in TASK_WEIGHTS):
        raise ValueError("training batch has no labels")
    return result


def transform_fit(features: np.ndarray, pca_dim: int | None = None) -> tuple[np.ndarray, dict]:
    embeddings = features[:, :EMBEDDING_DIM]
    mean = embeddings.mean(axis=0)
    standard_deviation = np.maximum(embeddings.std(axis=0), 0.05)
    standardized = np.clip((embeddings - mean) / standard_deviation, -10, 10)
    center = standardized.mean(axis=0)
    centered = standardized - center
    if pca_dim is None:
        projection = np.empty((EMBEDDING_DIM, 0), dtype=np.float64)
        transformed = centered
    else:
        if type(pca_dim) is not int or pca_dim < 1 or len(features) < 2:
            raise ValueError("PCA requires positive dimension and at least two training objects")
        _, _, right_vectors = np.linalg.svd(centered, full_matrices=False)
        dimensions = min(pca_dim, len(features) - 1, EMBEDDING_DIM)
        projection = right_vectors[:dimensions].T
        transformed = centered @ projection
    return transformed, {"mean": mean, "std": standard_deviation,
                         "center": center, "projection": projection}


def objective(parameters: np.ndarray, residual_features: np.ndarray, base_prior: np.ndarray,
              batch: dict, regularization: float, *, task_weights: dict | None = None,
              residual_limit: float | None = None) -> tuple[float, np.ndarray, dict]:
    weights = TASK_WEIGHTS if task_weights is None else task_weights
    dimension = residual_features.shape[1]
    correction = residual_features @ parameters[:dimension]
    derivative = 1.0
    if residual_limit is not None:
        if not math.isfinite(residual_limit) or not 0 < residual_limit <= 2:
            raise ValueError("invalid residual limit")
        bounded = np.tanh(correction / residual_limit)
        correction = residual_limit * bounded
        derivative = 1 - bounded ** 2
    utility = base_prior + correction
    threshold, log_temperature = parameters[-2:]
    temperature = math.exp(float(log_temperature))
    total_gradient = np.zeros_like(parameters)
    details = {}
    total_loss = 0.0
    for name in TASK_WEIGHTS:
        samples = batch[name]
        if not len(samples):
            details[name] = {"count": 0, "loss": None, "weighted_loss": 0.0,
                             "gradient_norm": 0.0, "weighted_gradient_norm": 0.0}
            continue
        sample_weights = samples[:, -1] / samples[:, -1].sum()
        targets = samples[:, -2]
        utility_gradient = np.zeros(len(utility), dtype=np.float64)
        task_gradient = np.zeros_like(parameters)
        indices = samples[:, 0].astype(np.int64)
        if name == "pairs":
            right_indices = samples[:, 1].astype(np.int64)
            margin = utility[indices] - utility[right_indices]
            loss = np.logaddexp(0.0, margin) - targets * margin
            coefficients = sample_weights * (sigmoid(margin) - targets)
            np.add.at(utility_gradient, indices, coefficients)
            np.add.at(utility_gradient, right_indices, -coefficients)
        elif name == "thumbs":
            logits = (utility[indices] - threshold) / temperature
            loss = np.logaddexp(0.0, logits) - targets * logits
            coefficients = sample_weights * (sigmoid(logits) - targets)
            np.add.at(utility_gradient, indices, coefficients / temperature)
            task_gradient[-2] = -coefficients.sum() / temperature
            task_gradient[-1] = -float(coefficients @ logits)
        else:
            predicted = sigmoid(utility[indices])
            error = predicted - targets
            delta = 0.15
            absolute = np.abs(error)
            loss = np.where(absolute <= delta, 0.5 * error ** 2 / delta, absolute - 0.5 * delta)
            coefficients = sample_weights * np.clip(error / delta, -1, 1) * predicted * (1 - predicted)
            np.add.at(utility_gradient, indices, coefficients)
        task_gradient[:dimension] = residual_features.T @ (utility_gradient * derivative)
        task_loss = float(sample_weights @ loss)
        task_weight = float(weights.get(name, 0.0))
        if not math.isfinite(task_weight) or task_weight < 0:
            raise ValueError("task weights must be finite and nonnegative")
        total_loss += task_weight * task_loss
        total_gradient += task_weight * task_gradient
        details[name] = {"count": len(samples), "loss": task_loss,
                         "weighted_loss": task_weight * task_loss,
                         "gradient_norm": float(np.linalg.norm(task_gradient)),
                         "weighted_gradient_norm": float(np.linalg.norm(task_weight * task_gradient))}
    penalty = 0.5 * regularization * float(parameters[:dimension] @ parameters[:dimension])
    calibration_penalty = 0.005 * float(parameters[-2:] @ parameters[-2:])
    total_loss += penalty + calibration_penalty
    total_gradient[:dimension] += regularization * parameters[:dimension]
    total_gradient[-2:] += 0.01 * parameters[-2:]
    details["regularization"] = penalty + calibration_penalty
    if not math.isfinite(total_loss) or not np.isfinite(total_gradient).all():
        raise ValueError("non-finite shared preference objective")
    return total_loss, total_gradient, details


def fit(batch: dict, *, regularization: float = 1.0, pca_dim: int | None = None,
        base_scale: float = 4.0, steps: int = 600,
        task_weights: dict | None = None, residual_limit: float | None = None) -> dict:
    batch = validate_batch(batch)
    if not math.isfinite(regularization) or regularization <= 0:
        raise ValueError("residual regularization must be finite and positive")
    if not math.isfinite(base_scale) or base_scale <= 0 or type(steps) is not int or steps < 1:
        raise ValueError("invalid base scale or iteration count")
    residual_features, transform = transform_fit(batch["features"], pca_dim)
    base_prior = base_scale * (batch["features"][:, EMBEDDING_DIM] - 0.5)
    parameters = np.zeros(residual_features.shape[1] + 2, dtype=np.float64)

    def evaluate(current):
        return objective(current, residual_features, base_prior, batch, regularization,
                         task_weights=task_weights, residual_limit=residual_limit)

    initial_loss, _, initial_details = evaluate(parameters)
    first_moment = np.zeros_like(parameters)
    second_moment = np.zeros_like(parameters)
    best_parameters = parameters.copy()
    best_loss = initial_loss
    stale_steps = 0
    iteration = 0
    for iteration in range(1, steps + 1):
        _, gradient, _ = evaluate(parameters)
        first_moment = 0.9 * first_moment + 0.1 * gradient
        second_moment = 0.999 * second_moment + 0.001 * gradient ** 2
        corrected_first = first_moment / (1 - 0.9 ** iteration)
        corrected_second = second_moment / (1 - 0.999 ** iteration)
        parameters -= 0.03 * corrected_first / (np.sqrt(corrected_second) + 1e-8)
        parameters[-2] = np.clip(parameters[-2], -8, 8)
        parameters[-1] = np.clip(parameters[-1], math.log(0.5), math.log(4.0))
        loss, _, _ = evaluate(parameters)
        if loss < best_loss:
            stale_steps = 0 if best_loss - loss > 1e-7 else stale_steps + 1
            best_loss = loss
            best_parameters = parameters.copy()
        else:
            stale_steps += 1
        if stale_steps >= 40:
            break
    parameters = best_parameters
    final_loss, _, final_details = evaluate(parameters)
    projection = transform["projection"]
    residual_weights = projection @ parameters[:-2] if projection.shape[1] else parameters[:-2]
    weights = np.r_[residual_weights, base_scale, 0.0]
    bias = -float(transform["center"] @ residual_weights)
    model = {"w": weights, "b": bias, "x_mean": np.r_[transform["mean"], 0.5, 0.0],
            "x_std": np.r_[transform["std"], 1.0, 1.0], "projection": projection,
            "base_scale": base_scale, "like_threshold": float(parameters[-2]),
            "like_temperature": math.exp(float(parameters[-1])),
            "label_schema": LABEL_SCHEMA, "output": "linear",
            "training": {"regularization": regularization, "pca_requested": pca_dim,
                         "residual_dimensions": residual_features.shape[1], "steps": iteration,
                         "task_weights": dict(TASK_WEIGHTS if task_weights is None else task_weights),
                         "initial_loss": initial_loss, "final_loss": final_loss,
                         "initial_tasks": initial_details, "final_tasks": final_details,
                         "quality_semantics": "observation-reliability-not-direct-preference"}}

    if residual_limit is not None:
        model.update(label_schema=BOUNDED_SCHEMA, output="bounded_residual",
                     residual_limit=residual_limit, pair_temperature=1.0)
        model["training"]["residual_limit"] = residual_limit
    return model


def predict(model: dict, features: np.ndarray) -> np.ndarray:
    values = np.asarray(features, dtype=np.float64)
    if values.shape[-1:] != (FEATURE_DIM,):
        raise ValueError("invalid preference prediction features")
    return scoring_inputs.utility(model, values)


def pair_probability(model: dict, left: np.ndarray, right: np.ndarray) -> np.ndarray:
    margin = predict(model, left) - predict(model, right)
    return sigmoid(margin / model.get("pair_temperature", 1.0))


def like_probability(model: dict, features: np.ndarray) -> np.ndarray:
    return sigmoid((predict(model, features) - model["like_threshold"]) / model["like_temperature"])


def validate_model(model: dict) -> None:
    for name in ("w", "x_mean", "x_std"):
        array = np.asarray(model[name])
        if array.shape != (FEATURE_DIM,) or not np.isfinite(array).all():
            raise ValueError(f"invalid shared model {name}")
    if np.any(np.asarray(model["x_std"]) <= 0):
        raise ValueError("shared model standard deviations must be positive")
    for name in ("b", "base_scale", "like_threshold", "like_temperature"):
        if not math.isfinite(float(model[name])):
            raise ValueError(f"invalid shared model {name}")
    if (model["base_scale"] <= 0 or not 0.5 <= model["like_temperature"] <= 4
            or abs(model["like_threshold"]) > 8):
        raise ValueError("shared model calibration is outside its contract")
    if (model["w"][512] != model["base_scale"] or model["w"][513] != 0
            or model["x_mean"][512] != 0.5 or model["x_std"][512] != 1):
        raise ValueError("shared model must preserve its base prior and exclude direct quality preference")
    if model.get("label_schema") == BOUNDED_SCHEMA:
        if not 0 < model["residual_limit"] <= 2 or not 0.5 <= model["pair_temperature"] <= 4:
            raise ValueError("invalid bounded preference parameters")
    projection = np.asarray(model["projection"])
    if (projection.ndim != 2 or projection.shape[0] != EMBEDDING_DIM
            or projection.shape[1] > EMBEDDING_DIM or not np.isfinite(projection).all()):
        raise ValueError("invalid shared model projection")


def shared_parameters(archive, schema: str, output: str) -> dict:
    """校验导入和本地加载的输出契约，避免有界残差按旧线性模型解释。"""
    bounded = schema == BOUNDED_SCHEMA
    if output != ("bounded_residual" if bounded else "linear"):
        raise ValueError(f"unsupported model output contract: {output!r}")
    if ("residual_limit" in archive or "pair_temperature" in archive) and not bounded:
        raise ValueError("bounded parameters require the bounded schema")
    if schema not in SHARED_SCHEMAS:
        return {}
    scalars = ["base_scale", "like_threshold", "like_temperature"]
    if bounded:
        scalars.extend(["residual_limit", "pair_temperature"])
    try:
        extra = {name: float(archive[name].item()) for name in scalars}
        extra["projection"] = archive["projection"]
        validate_model({"label_schema": schema, "w": archive["w"], "b": float(archive["b"].item()),
                        "x_mean": archive["x_mean"], "x_std": archive["x_std"], **extra})
    except (KeyError, TypeError) as exc:
        raise ValueError("shared preference model is missing its parameter contract") from exc
    return extra


def subset(batch: dict, selected: set[int]) -> dict:
    indices = sorted(selected)
    remap = {old: new for new, old in enumerate(indices)}
    result = {"features": np.asarray(batch["features"])[indices]}
    for name in ("identity_ids", "group_ids", "base_scores"):
        if name in batch:
            result[name] = [batch[name][index] for index in indices]
    for name, columns in (("pairs", 4), ("thumbs", 3), ("scores", 3)):
        samples = []
        for sample in batch.get(name, []):
            object_indices = sample[:2] if name == "pairs" else sample[:1]
            if all(int(index) in selected for index in object_indices):
                samples.append([remap[int(index)] for index in object_indices] + list(sample[len(object_indices):]))
        result[name] = np.asarray(samples, dtype=np.float64).reshape(-1, columns)
    return result
