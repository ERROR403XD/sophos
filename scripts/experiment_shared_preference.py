"""冻结副本上的共享偏好候选实验；历史回归不参与选参，也不允许发布。"""
from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config import settings
from app.db.migrations import run_migrations
from app.db.models import Base
from app.services import (personalizer, preference_dataset, preference_learning,
                          preference_protocol, preference_training, scoring_inputs)
from evaluate_preference_snapshot import evaluate
from freeze_preference_snapshot import file_hash


def write_candidate(directory: Path, model: dict, manifest: dict) -> dict:
    directory.mkdir(parents=True, exist_ok=False)
    fields = (preference_learning.BOUNDED_ARRAYS if "residual_limit" in model
              else preference_learning.SHARED_ARRAYS)
    arrays = {name: model[name] for name in fields}
    path = directory / "v1.npz"
    with path.open("xb") as stream:
        np.savez(stream, **arrays, training_manifest=json.dumps(manifest, sort_keys=True))
    metadata = {"version": "v1", "feature_schema": personalizer.FEATURE_SCHEMA_ID,
                "label_schema": model["label_schema"], "output": model["output"],
                "model_family": "regularized-base-residual", "training": model["training"],
                "candidate_is_release_eligible": False}
    with (directory / "v1.meta.json").open("x", encoding="utf-8") as stream:
        json.dump(metadata, stream, ensure_ascii=False, indent=2, allow_nan=False)
    loaded = personalizer._load(directory.parent, "v1")
    return loaded


def prototype_prediction(training: dict, features: np.ndarray) -> np.ndarray:
    train_features = training["features"][:, :512].astype(np.float64)
    train_features /= np.maximum(np.linalg.norm(train_features, axis=1, keepdims=True), 1e-12)
    coefficients = np.zeros(len(train_features))
    for name in ("thumbs", "scores"):
        samples = training[name]
        for position, target, weight in samples:
            coefficients[int(position)] += preference_learning.TASK_WEIGHTS[name] * (2 * target - 1) * weight / max(1, len(samples))
    for left, right, target, weight in training["pairs"]:
        value = (2 * target - 1) * weight / max(1, len(training["pairs"]))
        coefficients[int(left)] += value
        coefficients[int(right)] -= value
    prototype = coefficients @ train_features
    prototype /= max(float(np.linalg.norm(prototype)), 1e-12)
    values = features[:, :512].astype(np.float64)
    values /= np.maximum(np.linalg.norm(values, axis=1, keepdims=True), 1e-12)
    return 4 * (features[:, 512] - 0.5) + values @ prototype


def regression_report(baseline: dict, predictions: dict[str, dict[int, float]]) -> dict:
    groups = {int(identifier): assignment["group"] for identifier, assignment in
              baseline["splits"]["group_assignments"].items()}
    result = {}
    for name, values in predictions.items():
        rows = []
        for pair in baseline["predictions"]:
            left, right = pair["left"], pair["right"]
            if left not in values or right not in values:
                continue
            predicted = left if values[left] > values[right] else right
            rows.append({**pair, "personal_correct": int(predicted == pair["winner"]),
                         "personal_margin": values[left] - values[right]})
        count = len(rows)
        correct = sum(row["personal_correct"] for row in rows)
        result[name] = {"pairs": count, "correct": correct,
                        "accuracy": correct / count if count else None,
                        "prediction_ties": int(sum(row["personal_margin"] == 0 for row in rows)),
                        "comparisons": {}}
        for reference, reference_key in (("base", "base_correct"), ("active", "personal_correct")):
            original = {pair["pair_id"]: pair[reference_key] for pair in baseline["predictions"]}
            compared = [{**row, "base_correct": original[row["pair_id"]]} for row in rows]
            result[name]["comparisons"][reference] = {
                stratum: preference_protocol.paired_comparison(
                    compared if stratum == "overall" else [row for row in compared if row["stratum"] == stratum], groups)
                for stratum in ("overall", "near", "far")}
    return result


def historical_comparison(baseline, training_ids, predictions, temperature):
    """所有模型共用同一批历史胜负对，另核对排除任一训练关联组后的子集。"""
    groups = {int(key): value["group"] for key, value in baseline["splits"]["group_assignments"].items()}
    trained = {groups[i] for i in training_ids}
    active_ids = baseline["training_manifest"].get("identity_ids")
    active = {groups[i] for i in active_ids} if active_ids else set()
    rows = []
    for pair in baseline["predictions"]:
        left, right = pair["left"], pair["right"]
        roots = {groups[left], groups[right]}
        if not roots.isdisjoint(trained):
            raise ValueError("historical regression overlaps candidate training")
        sign = 1 if pair["winner"] == left else -1
        margins = {"base": pair["base_margin"], "active": pair["personal_margin"]}
        margins.update({name: values[left] - values[right] for name, values in predictions.items()})
        if any(value is None or not np.isfinite(value) for value in margins.values()):
            raise ValueError("incomplete historical comparison")
        rows.append((pair["stratum"], roots.isdisjoint(active),
                     {name: sign * value for name, value in margins.items()}))

    def summarize(subset):
        if not subset:
            return {"pairs": 0}
        result = {"pairs": len(subset)}
        for name in subset[0][2]:
            differences = np.array([row[2][name] for row in subset])
            result[name] = {"correct": int((differences > 0).sum()),
                            "ties": int((differences == 0).sum())}
            if name == "bounded":
                for label, scale in (("raw", 1.0), ("calibrated", temperature)):
                    result[name][label] = {
                        "log_loss": float(np.logaddexp(0, -differences / scale).mean()),
                        "brier": float(np.square(preference_learning.sigmoid(-differences / scale)).mean())}
        return result

    cohorts = {"all": rows}
    if active_ids:
        cohorts["disjoint_from_both"] = [row for row in rows if row[1]]
    return {key: {name: summarize([row for row in cohort if name == "overall" or row[0] == name])
                  for name in ("overall", "near", "far")} for key, cohort in cohorts.items()}


def experiment(snapshot: Path, output: Path) -> dict:
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    evaluate(snapshot, output / "baseline.json")
    baseline = json.loads((output / "baseline.json").read_text(encoding="utf-8"))
    database = output / "working.db"
    shutil.copyfile(snapshot / "sophos.db", database)
    database.chmod(0o600)
    if file_hash(database) != baseline["snapshot"]["database_sha256"]:
        raise ValueError("working copy mismatch")
    settings.db_path = database
    settings.data_dir = output
    settings.models_dir = snapshot / "models"
    engine = create_engine(f"sqlite:///{database}")
    Base.metadata.create_all(engine)
    run_migrations(engine)
    with Session(engine, expire_on_commit=False, autoflush=False) as session:
        pointer = scoring_inputs.active_publication(session)
        started = time.perf_counter()
        corpus = preference_dataset.build(session, settings.final_models_dir())
        session.commit()
        dataset_seconds = time.perf_counter() - started
        training = corpus["partitions"]["training"]
        expected = baseline["splits"]["partitions"]["training"]
        for name, key in (("scores", "score_rating_ids"), ("thumbs", "thumbs_rating_ids"), ("pairs", "pair_ids")):
            label_key = "pair_id" if name == "pairs" else "rating_id"
            actual = sorted(label[label_key] for label in training["manifest"]["labels"][name])
            if actual != expected[key]:
                raise ValueError(f"training boundary mismatch for {name}")
        print(json.dumps({"stage": "training", "counts": {name: len(training[name])
              for name in preference_learning.TASK_WEIGHTS}}), flush=True)
        started = time.perf_counter()
        selected = preference_training.select_and_fit(training, legacy=True)
        bounded = preference_training.select_and_fit(training)
        training_seconds = time.perf_counter() - started
        manifest = {"schema": "training-objects-v1", "dataset_id": corpus["dataset_id"],
                    "identity_ids": training["identity_ids"],
                    "rating_ids": sorted(label["rating_id"] for name in ("thumbs", "scores")
                                         for label in training["manifest"]["labels"][name]),
                    "pair_ids": sorted(label["pair_id"] for label in training["manifest"]["labels"]["pairs"]),
                    "partition_manifest": training["manifest"], "selection": selected["selection"]}
        candidate = write_candidate(output / "models" / "personalizer", selected["model"], manifest)
        frozen = write_candidate(output / "bounded" / "personalizer", bounded["model"],
                                 {**manifest, "selection": bounded["selection"]})
        print(json.dumps({"stage": "bounded_frozen", "model_hash": frozen["model_hash"],
                          "configuration": bounded["selection"]["selected_configuration"]}), flush=True)
        print(json.dumps({"stage": "candidate_frozen", "model_hash": candidate["model_hash"],
                          "configuration": selected["selection"]["selected_configuration"]}), flush=True)
        started = time.perf_counter()
        control_metadata = personalizer.train(session, output / "linear-control")
        linear_seconds = time.perf_counter() - started
        control = personalizer._load(output / "linear-control", control_metadata["version"])
        pointer_preserved = pointer == scoring_inputs.active_publication(session)
    engine.dispose()
    source_path = (snapshot / "sophos.db").resolve(strict=True)
    with sqlite3.connect(source_path.as_uri() + "?mode=ro&immutable=1", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        objects = preference_protocol.load_objects(connection, {
            int(identifier) for identifier in baseline["splits"]["group_assignments"]})
    identifiers = sorted(identifier for identifier, record in objects.items() if record["feature"] is not None)
    features = np.stack([objects[identifier]["feature"] for identifier in identifiers])
    predictions = {
        "shared_residual": dict(zip(identifiers, preference_learning.predict(candidate, features))),
        "legacy_linear_same_training_pool": {identifier: scoring_inputs.predict(control, objects[identifier]["feature"])
                                              for identifier in identifiers},
        "fixed_similarity_prototype": dict(zip(identifiers, prototype_prediction(training, features))),
    }
    bounded_predictions = dict(zip(identifiers, preference_learning.predict(frozen, features)))
    comparison = historical_comparison(baseline, training["identity_ids"], {
        "shared": predictions["shared_residual"], "bounded": bounded_predictions,
    }, frozen["pair_temperature"])
    predictions["bounded"] = bounded_predictions
    catboost = {"status": "not_run", "reason": "catboost dependency unavailable"}
    if importlib.util.find_spec("catboost") is not None:
        from catboost import CatBoostRanker, Pool
        decisive = training["pairs"][training["pairs"][:, 2] != 0.5]
        comparisons = [[int(left), int(right)] if target == 1 else [int(right), int(left)]
                       for left, right, target, _ in decisive]
        pool = Pool(training["features"][:, :513], label=np.zeros(len(training["features"])),
                    group_id=np.zeros(len(training["features"]), dtype=int), pairs=comparisons)
        ranker = CatBoostRanker(loss_function="PairLogit", iterations=300, depth=4,
            l2_leaf_reg=10, random_seed=preference_protocol.SEED, thread_count=2,
            verbose=False, allow_writing_files=False, allow_const_label=True)
        started = time.perf_counter()
        ranker.fit(pool)
        catboost = {"status": "evaluated", "seconds": time.perf_counter() - started,
                    "configuration": {"iterations": 300, "depth": 4, "l2_leaf_reg": 10}}
        ranker.save_model(str(output / "pairlogit.cbm"))
        predictions["fixed_catboost_pairlogit"] = dict(zip(identifiers, ranker.predict(features[:, :513])))
    report = {"protocol": "shared-preference-experiment-v1", "candidate_model_hash": candidate["model_hash"],
              "bounded_model_hash": frozen["model_hash"], "bounded_selection": bounded["selection"],
              "historical_comparison": comparison,
              "baseline_report_hash": baseline["report_hash"], "dataset_revision": corpus["revision"],
              "training_manifest_hash": training["manifest"]["hash"], "selection": selected["selection"],
              "task_diagnostics": selected["model"]["training"],
              "partition_counts": {role: {name: len(dataset[name]) for name in preference_learning.TASK_WEIGHTS}
                                   for role, dataset in corpus["partitions"].items()},
              "retrospective_validation": preference_training.metrics(candidate, corpus["partitions"]["validation"]),
              "historical_regression_not_fresh": regression_report(baseline, predictions),
              "catboost": catboost, "fresh_test": {"status": "insufficient", "consumed": False},
              "release_decision": "keep_current_model_insufficient_fresh_evidence",
              "active_pointer_preserved": pointer_preserved,
              "seconds": {"dataset": dataset_seconds, "shared_training_cv": training_seconds,
                          "legacy_control_training": linear_seconds},
              "snapshot_sha256": file_hash(source_path)}
    serialized_report = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    with (output / "report.json").open("x", encoding="utf-8") as stream:
        stream.write(serialized_report + "\n")
    if report["snapshot_sha256"] != baseline["snapshot"]["database_sha256"] or not pointer_preserved:
        raise ValueError("experiment altered protected state")
    return {"bounded_comparison": comparison,
            "selection": selected["selection"]["selected_configuration"], "seconds": report["seconds"],
            "regression": {name: {key: value[key] for key in ("pairs", "correct", "accuracy")}
                           for name, value in report["historical_regression_not_fresh"].items()},
            "release_decision": report["release_decision"], "catboost": catboost}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    print(json.dumps(experiment(arguments.snapshot, arguments.output), ensure_ascii=False, indent=2))
