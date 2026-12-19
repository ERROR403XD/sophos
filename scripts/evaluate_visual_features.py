"""T4/T5 固定特征实验：训练侧选参、历史回归与量化稳定性分别报告。"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sqlite3
import sys
import time

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.services import observation_experiments, preference_learning, preference_protocol, preference_training
from app.services.frozen_features import checksum, learning_input
from app.services.scoring_crops import digest
from prepare_visual_experiment import write_json


def load_features(directory: Path, name: str, variant: str) -> tuple[dict, dict]:
    stem = f"{name}-{variant}"
    report = json.loads((directory / f"{stem}.json").read_text(encoding="utf-8"))
    if digest({key: value for key, value in report.items() if key != "hash"}) != report["hash"]:
        raise ValueError("feature report hash mismatch")
    path = directory / f"{stem}.npz"
    if checksum(path) != report["feature_file_sha256"]:
        raise ValueError("frozen feature file hash mismatch")
    with np.load(path, allow_pickle=False) as archive:
        features = {str(identifier): values for identifier, values in zip(archive["observation_ids"], archive["features"])}
    return features, report


def batch(connection, baseline, objects, role, features, training_groups=None):
    partition = baseline["splits"]["partitions"][role]
    ratings = {row["id"]: dict(row) for row in connection.execute("SELECT * FROM user_rating")}
    pairs = {row["id"]: dict(row) for row in connection.execute("SELECT * FROM pair_comparison")}
    labels = {"scores": [], "thumbs": [], "pairs": []}
    missing = Counter()
    for name, key in (("scores", "score_rating_ids"), ("thumbs", "thumbs_rating_ids"), ("pairs", "pair_ids")):
        for identifier in partition[key]:
            row = pairs[identifier] if name == "pairs" else ratings[identifier]
            ids = [row["winner_identity_id"], row["loser_identity_id"]] if name == "pairs" else [row["identity_id"]]
            if not all(identity_id in features for identity_id in ids):
                missing[name] += 1
                continue
            target = 1.0 if name == "pairs" else ((int(row["rating_value"]) - 1) / 9 if name == "scores"
                                                   else float(row["rating_value"] == "up"))
            labels[name].append({"identity_ids": ids, "target": target, "source_id": identifier})
    identifiers = sorted({identifier for values in labels.values() for sample in values for identifier in sample["identity_ids"]})
    positions = {identifier: index for index, identifier in enumerate(identifiers)}
    result = {"features": np.stack([features[identifier] for identifier in identifiers]) if identifiers else np.empty((0, 514)),
              "identity_ids": identifiers, "group_ids": [(training_groups or {}).get(identifier,
                  baseline["splits"]["group_assignments"][str(identifier)]["group"]) for identifier in identifiers],
              "base_scores": [objects[identifier]["base_score"] for identifier in identifiers],
              "manifest": {"role": role, "labels": labels, "missing_labels": dict(missing)}}
    for name, columns in (("pairs", 4), ("thumbs", 3), ("scores", 3)):
        result[name] = np.asarray([[positions[identifier] for identifier in sample["identity_ids"]] + [sample["target"], 1.0]
                                  for sample in labels[name]], dtype=np.float64).reshape(-1, columns)
    return result


def comparison(baseline, predictions, pairs=None):
    source = baseline["predictions"] if pairs is None else pairs
    groups = {int(identifier): assignment["group"] for identifier, assignment in baseline["splits"]["group_assignments"].items()}
    rows = []
    missing = []
    for pair in source:
        left, right = pair["left"], pair["right"]
        if left not in predictions or right not in predictions:
            missing.append(pair["pair_id"])
            continue
        margin = float(predictions[left] - predictions[right])
        predicted = left if margin > 0 else right if margin < 0 else None
        rows.append({**pair, "personal_correct": int(predicted == pair["winner"]), "margin": margin})
    reports = {}
    for reference, margin_key in (("base", "base_margin"), ("active", "personal_margin")):
        compared = []
        for row in rows:
            margin = row[margin_key]
            predicted = row["left"] if margin > 0 else row["right"] if margin < 0 else None
            compared.append({**row, "base_correct": int(predicted == row["winner"])})
        reports[reference] = {stratum: preference_protocol.paired_comparison(
            compared if stratum == "overall" else [row for row in compared if row["stratum"] == stratum], groups)
            for stratum in ("overall", "near", "far")}
    return {"expected_pairs": len(source), "pairs": len(rows), "missing_pair_ids": missing,
            "correct": sum(row["personal_correct"] for row in rows),
            "accuracy": sum(row["personal_correct"] for row in rows) / len(rows) if rows else None,
            "prediction_ties": sum(row["margin"] == 0 for row in rows), "comparisons": reports,
            "strata": {stratum: {"pairs": sum(row["stratum"] == stratum for row in rows),
                                  "correct": sum(row["personal_correct"] for row in rows if row["stratum"] == stratum)}
                        for stratum in ("near", "far")}}


def predict(model, features):
    identifiers = sorted(features)
    return dict(zip(identifiers, map(float, preference_learning.predict(model, np.stack([features[identifier] for identifier in identifiers])))))


def rank_correlation(before, after):
    ranks = []
    for values in (before, after):
        _, inverse, counts = np.unique(values, return_inverse=True, return_counts=True)
        average = np.cumsum(counts) - (counts - 1) / 2
        ranks.append(average[inverse])
    if len(before) < 2 or any(np.std(values) == 0 for values in ranks):
        return None
    return float(np.corrcoef(*ranks)[0, 1])


def stability(reference, candidate, baseline):
    identifiers = sorted(set(reference) & set(candidate))
    before = np.asarray([reference[identifier] for identifier in identifiers])
    after = np.asarray([candidate[identifier] for identifier in identifiers])
    before_order = sorted(identifiers, key=lambda identifier: (-reference[identifier], identifier))
    after_order = sorted(identifiers, key=lambda identifier: (-candidate[identifier], identifier))
    pairs = [pair for pair in baseline["predictions"] if pair["left"] in reference and pair["right"] in reference
             and pair["left"] in candidate and pair["right"] in candidate]
    return {"objects": len(identifiers), "utility_mae": float(np.mean(np.abs(before - after))),
            "utility_error_p95": float(np.quantile(np.abs(before - after), .95)),
            "spearman": rank_correlation(before, after),
            "topk_overlap": {str(count): len(set(before_order[:count]) & set(after_order[:count])) / min(count, len(identifiers))
                             for count in (10, 50, 100)},
            "historical_pairs": len(pairs),
            "pair_order_changes": int(sum(np.sign(reference[pair["left"]] - reference[pair["right"]]) !=
                                           np.sign(candidate[pair["left"]] - candidate[pair["right"]]) for pair in pairs))}


def video_experiment(connection, baseline):
    videos = defaultdict(list)
    version = baseline["snapshot"]["model_version"]
    pointers = baseline["snapshot"]["pointers"]
    run_id = pointers.get("active_score_run_id")
    if isinstance(run_id, str):
        run_id = json.loads(run_id)
    for row in connection.execute("""SELECT i.id,i.video_id,i.mean_embedding,s.base_score,
        published.score AS active_score FROM face_identity i
        JOIN face_score s ON s.identity_id=i.id LEFT JOIN face f ON f.id=i.rep_face_id
        LEFT JOIN identity_score_run published ON published.identity_id=i.id AND published.run_id=?
        WHERE s.base_score IS NOT NULL AND (i.n_samples>=2 OR coalesce(f.quality_score,0)>=0.35)""", (run_id,)):
        values = np.frombuffer(row["mean_embedding"], dtype=np.float32) if row["mean_embedding"] else None
        videos[row["video_id"]].append({"identity_id": row["id"], "embedding": values, "base": row["base_score"],
            "active": row["active_score"]})
    results = {}
    for name in ("base", "active"):
        pool = {video_id: rows for video_id, rows in videos.items() if all(row[name] is not None for row in rows)}
        scores = {}
        details = []
        for video_id, rows in pool.items():
            values = [{**row, "score": row[name]} for row in rows]
            raw = observation_experiments.video_topk(values, topk=3)
            dedup = observation_experiments.video_topk(values, topk=3, deduplicate=True)
            scores[video_id] = {"raw": raw["score"], "dedup": dedup["score"],
                                "top1": observation_experiments.video_topk(values, topk=1, deduplicate=True)["score"]}
            if raw["selected_identity_ids"] != dedup["selected_identity_ids"]:
                details.append({"video_id": video_id, "raw": raw, "dedup": dedup})
        rankings = {strategy: sorted(scores, key=lambda identifier: (-scores[identifier][strategy], identifier))
                    for strategy in ("raw", "dedup", "top1")}
        raw = rankings["raw"]
        results[name] = {"complete_videos": len(pool), "incomplete_videos": len(videos) - len(pool),
            "changed_selections": len(details), "selection_changes": details,
            "score_change_mae": float(np.mean([abs(value["raw"] - value["dedup"]) for value in scores.values()])) if scores else None,
            "overlap": {strategy: {str(count): len(set(raw[:count]) & set(rankings[strategy][:count])) / min(count, len(raw))
                                   for count in (10, 50, 100)} for strategy in ("dedup", "top1")} if raw else {},
            "heldout_ranking_metrics": observation_experiments.heldout_ranking_metrics(raw, {}, set(raw))}
    return {"protocol": "fixed-complete-link-cos075-top1-top3-v1", "eligible_videos": len(videos),
            "active_model": version, "active_run_id": run_id,
            "active_score_source": "frozen published identity_score_run; legacy snapshot has no per-object input revision",
            "strategies": results, "production_aggregation_modified": False,
            "preference_metric_limitation": "no complete independently heldout video relevance pool; ranking overlap is stability only"}


def evaluate(snapshot, baseline_path, inputs, feature_directory, output):
    output.mkdir(parents=True, exist_ok=False)
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    if preference_protocol.digest({key: value for key, value in baseline.items() if key != "report_hash"}) != baseline["report_hash"]:
        raise ValueError("baseline report hash mismatch")
    reference_path = baseline_path.parent / "models" / "personalizer" / "v1.npz"
    with np.load(reference_path, allow_pickle=False) as archive:
        training_reference = json.loads(str(archive["training_manifest"]))["partition_manifest"]
        reference_model = {field: archive[field] for field in ("w", "b", "x_mean", "x_std", "like_threshold", "like_temperature")}
    training_groups = dict(zip(training_reference["identity_ids"], training_reference["group_ids"]))
    database = snapshot / "sophos.db"
    if checksum(database) != baseline["snapshot"]["database_sha256"]:
        raise ValueError("source snapshot hash mismatch")
    source = json.loads((inputs / "observations.json").read_text(encoding="utf-8"))
    if digest({key: value for key, value in source.items() if key != "hash"}) != source["hash"]:
        raise ValueError("observations manifest hash mismatch")
    observations = {item["observation_id"]: item for item in source["observations"] if item["status"] == "ready"}
    representatives = {item["identity_id"]: identifier for identifier, item in observations.items() if item["representative"]}
    arrays, timings = {}, {}
    for name, variant in (("scut", "float"), ("clip", "float"), ("dinov2-small", "float"), ("dinov2-small", "quantized"),
                          ("dinov3-vits16", "float"), ("dinov3-vits16", "quantized")):
        key = name + ":" + variant
        arrays[key], timings[key] = load_features(feature_directory, name, variant)
        if timings[key]["observations_hash"] != source["hash"]:
            raise ValueError("models used different observation inputs")
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro&immutable=1", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        objects = preference_protocol.load_objects(connection, set(map(int, baseline["splits"]["group_assignments"])))
        common = {identifier for identifier, observation_id in representatives.items()
                  if identifier in objects and objects[identifier]["feature"] is not None
                  and objects[identifier]["base_score"] is not None
                  and all(observation_id in values for values in arrays.values())}
        matrices = {name: {identifier: learning_input(values[representatives[identifier]], objects[identifier]["base_score"])
                          for identifier in sorted(common)} for name, values in arrays.items()}
        matrices["identification:control"] = {identifier: objects[identifier]["feature"] for identifier in sorted(common)}
        models, predictions, experiments = {}, {}, {}
        for key in ("identification:control", "scut:float", "clip:float", "dinov2-small:float", "dinov3-vits16:float"):
            training = batch(connection, baseline, objects, "training", matrices[key], training_groups)
            if not set(training["identity_ids"]) <= set(training_groups):
                raise ValueError("training objects differ from the frozen T3 training protocol")
            validation = batch(connection, baseline, objects, "validation", matrices[key])
            tick = time.perf_counter()
            fitted = preference_training.select_and_fit(training, legacy=True)
            models[key] = fitted["model"]
            if key == "identification:control":
                for field, values in reference_model.items():
                    np.testing.assert_allclose(fitted["model"][field], values, rtol=1e-10, atol=1e-12)
            name = key.replace(":", "-")
            with (output / f"{name}-head.npz").open("xb") as stream:
                np.savez(stream, **{field: fitted["model"][field] for field in
                    ("w", "b", "x_mean", "x_std", "projection", "base_scale", "like_threshold", "like_temperature")})
            write_json(output / f"{name}-selection.json", fitted["selection"])
            predictions[key] = predict(fitted["model"], matrices[key])
            experiments[key] = {"training_seconds": time.perf_counter() - tick,
                "selection": fitted["selection"], "training_manifest": training["manifest"],
                "validation": preference_training.metrics(fitted["model"], validation),
                "historical_regression_not_fresh": comparison(baseline, predictions[key])}
            print(json.dumps({"stage": "fitted", "model": key, "configuration": fitted["selection"]["selected_configuration"],
                              "correct": experiments[key]["historical_regression_not_fresh"]["correct"],
                              "pairs": experiments[key]["historical_regression_not_fresh"]["pairs"]}), flush=True)
        quantization = {}
        for name in ("dinov2-small", "dinov3-vits16"):
            reference, quantized = name + ":float", name + ":quantized"
            predictions[quantized] = predict(models[reference], matrices[quantized])
            vectors = [np.stack([arrays[key][representatives[identifier]] for identifier in sorted(common)])
                       for key in (reference, quantized)]
            cosine = np.sum(vectors[0] * vectors[1], axis=1) / (np.linalg.norm(vectors[0], axis=1) * np.linalg.norm(vectors[1], axis=1))
            quantization[name] = {"float_head_and_scaler_frozen": True, "cosine_min": float(cosine.min()),
                "cosine_median": float(np.median(cosine)), "cosine_p05": float(np.quantile(cosine, .05)),
                "ranking": stability(predictions[reference], predictions[quantized], baseline),
                "historical_regression_not_fresh": comparison(baseline, predictions[quantized])}
        by_identity = defaultdict(list)
        for identifier, observation in observations.items():
            if observation["identity_id"] in common and identifier in arrays["scut:float"]:
                by_identity[observation["identity_id"]].append({**observation, "feature": arrays["scut:float"][identifier]})
        aggregates = {identifier: observation_experiments.aggregate(values) for identifier, values in by_identity.items()}
        aggregate_matrix = {identifier: learning_input(value["feature"], objects[identifier]["base_score"])
                            for identifier, value in aggregates.items()}
        aggregate_predictions = predict(models["scut:float"], aggregate_matrix)
        training_ids = batch(connection, baseline, objects, "training", matrices["scut:float"], training_groups)["identity_ids"]
        training_embeddings = np.stack([objects[identifier]["feature"][:512] for identifier in training_ids])
        exposure = {identifier: observation_experiments.person_exposure(objects[identifier]["feature"][:512], training_embeddings)
                    for identifier in common}
        strata = defaultdict(list)
        for pair in baseline["predictions"]:
            if pair["left"] in exposure and pair["right"] in exposure:
                statuses = {exposure[identifier]["stratum"] for identifier in (pair["left"], pair["right"])}
                strata[next(iter(statuses)) if len(statuses) == 1 else "mixed"].append(pair)
        multiframe = {"fixed_model": "scut:float", "model_retrained": False,
            "observation_counts": dict(Counter(str(item["count"]) for item in aggregates.values())),
            "changed_objects": sum(item["count"] > 1 for item in aggregates.values()),
            "sources": {str(identifier): {key: value for key, value in item.items() if key != "feature"}
                        for identifier, item in aggregates.items()},
            "person_exposure_counts": dict(Counter(value["stratum"] for value in exposure.values())),
            "historical_regression_not_fresh": comparison(baseline, aggregate_predictions),
            "stratified_pairs": {name: {"representative": comparison(baseline, predictions["scut:float"], pairs),
                                        "median": comparison(baseline, aggregate_predictions, pairs)} for name, pairs in strata.items()},
            "ranking": stability(predictions["scut:float"], aggregate_predictions, baseline),
            "limitation": "similarity is a person proxy; training-object alternate views have no independent frame preference labels"}
        videos = video_experiment(connection, baseline)
    report = {"protocol": "frozen-visual-comparison-v1", "baseline_report_hash": baseline["report_hash"],
              "training_group_reference_sha256": checksum(reference_path),
              "identification_control_reproduces_t3_parameters": True,
              "observations_hash": source["hash"], "common_identities": len(common),
              "expected_identities": len(baseline["splits"]["group_assignments"]),
              "missing_identity_ids": sorted(set(map(int, baseline["splits"]["group_assignments"])) - common),
              "coverage": {key: {"ready": value["ready"], "expected": value["expected"], "missing": value["missing"]} for key, value in timings.items()},
              "preference_feature_dimensions": {key: value["contract"]["feature_dim"] for key, value in timings.items()},
              "zero_padding": "DINO384 stored as first384 of512 with constant zeros; base prior index512 and no quality preference",
              "experiments": experiments, "quantization": quantization, "timings": timings,
              "multiframe": multiframe, "videos": videos,
              "release_decision": "keep_current_insufficient_independent_fresh_evidence",
              "fresh_test_consumed": False, "production_scores_or_models_modified": False,
              "snapshot_sha256_after": checksum(database)}
    if report["snapshot_sha256_after"] != baseline["snapshot"]["database_sha256"]:
        raise ValueError("protected snapshot changed")
    report["hash"] = digest(report)
    write_json(output / "report.json", report)
    write_json(output / "predictions.json", {key: {str(identifier): value for identifier, value in values.items()}
                                           for key, values in {**predictions, "scut:median": aggregate_predictions}.items()})
    return {"hash": report["hash"], "common_identities": len(common), "release_decision": report["release_decision"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "baseline", "inputs", "features", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    arguments = parser.parse_args()
    print(json.dumps(evaluate(arguments.snapshot, arguments.baseline, arguments.inputs, arguments.features, arguments.output)))
