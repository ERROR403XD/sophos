"""S5 冻结快照回放。仅输出汇总统计，不读取媒体或写入数据库。"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import asdict, replace
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.services import aggregator, personalizer, preference_learning, scoring_inputs
from app.services.video_ranking import Candidate, Policy, person_groups, top_mean
from evaluate_visual_features import rank_correlation
from freeze_preference_snapshot import file_hash


@lru_cache(maxsize=512)
def budget_weights(n, budget, k):
    """从 n 人等概率无放回选 budget 人。枚举排在当前人前面的入选人数。"""
    if not 1 <= k <= budget <= n:
        raise ValueError("invalid sampling budget")
    denominator = math.comb(n, budget) * k
    return tuple(sum(math.comb(i, j) * math.comb(n - 1 - i, budget - 1 - j)
                     for j in range(k)) / denominator for i in range(n))


def variants(candidates, groups, scores, policy):
    k = policy.topk
    raw = sorted((scores[row.identity_id] for row in candidates), reverse=True)
    representatives = sorted((scores[group[0]] for group in groups), reverse=True)
    best = representatives[:k]
    budget = min(len(groups), policy.budget)
    weights = budget_weights(len(groups), budget, len(best))
    fixed, _ = top_mean(groups, scores, policy)
    # 同一预算下比较三种位置权重，独立观察去重和预算的贡献。
    selected = sorted((scores[g[0]] for g in groups[:budget]), reverse=True)[:k]
    weighted = np.average(selected, weights=range(len(selected), 0, -1))
    budgets = {f"budget_{size}": top_mean(groups, scores, replace(policy, budget=size))[0]
               for size in (3, 6, 12, 24, 48) if size >= k}
    return {**budgets, "legacy": round(sum(raw[:k]) / min(k, len(raw)), 2),
            "dedup": round(sum(best) / len(best), 2),
            "expected": round(sum(w * x for w, x in zip(weights, representatives)), 2),
            "fixed": fixed, "top1": round(selected[0], 2),
            "weighted": round(float(weighted), 2), "median": round(float(np.median(selected)), 2)}


def metrics(videos, scores):
    ids = sorted(scores)
    timed = [i for i in ids if videos[i]["duration"] is not None]
    result = {}
    if not ids:
        return {"videos": 0, "timed": 0, "methods": {}}
    for method in scores[ids[0]]:
        values = [scores[i][method] for i in ids]
        order = sorted(ids, key=lambda i: (-scores[i][method], -i))
        result[method] = {
            "mean": float(np.mean(values)),
            "rho_identity_count": rank_correlation(values, [videos[i]["identities"] for i in ids]),
            "rho_duration": rank_correlation([scores[i][method] for i in timed],
                                             [videos[i]["duration"] for i in timed]),
            "head_mean_identities": float(np.mean([videos[i]["identities"] for i in order[:100]])),
            "changed": sum(scores[i][method] != scores[i]["legacy"] for i in ids),
        }
        for reference in ("legacy", "fixed"):
            original = sorted(ids, key=lambda i: (-scores[i][reference], -i))
            result[method][reference] = {
                "rho": rank_correlation(values, [scores[i][reference] for i in ids]),
                "overlap": {str(n): len(set(order[:n]) & set(original[:n])) for n in (10, 100, 500)}}
    return {"videos": len(ids), "timed": len(timed), "methods": result}


def stored_correlations(videos, stored, index):
    ids = [i for i, row in stored.items() if i in videos and row[index] is not None]
    timed = [i for i in ids if videos[i]["duration"] is not None]
    return {"videos": len(ids), "timed": len(timed),
            "rho_identity_count": rank_correlation([stored[i][index] for i in ids],
                                                   [videos[i]["identities"] for i in ids]),
            "rho_duration": rank_correlation([stored[i][index] for i in timed],
                                             [videos[i]["duration"] for i in timed])}


def score_hash(rows):
    payload = sorted((video, values["fixed"]) for video, values in rows.items())
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def load_inputs(db, models, run_id):
    times = defaultdict(list)
    for video, identity, timestamp in db.execute(
            "SELECT video_id, identity_id, timestamp_sec FROM face WHERE identity_id IS NOT NULL"):
        times[video, identity].append(timestamp)
    videos = {}
    for video, duration in db.execute("SELECT id, duration_sec FROM video WHERE status='done'"):
        videos[video] = {"duration": duration if duration and math.isfinite(duration) and duration > 0 else None,
                         "identities": 0, "candidates": []}
    published = {i: (raw, score) for i, raw, score in db.execute(
        "SELECT identity_id,raw_score,score FROM identity_score_run WHERE run_id=?", (run_id,))}
    base = {}
    unbound = 0
    utilities = {name: {} for name in models}
    for key, video, samples, blob, score, quality, owner, source in db.execute("""
            SELECT i.id, i.video_id, i.n_samples, i.mean_embedding, s.base_score, f.quality_score,
                   f.identity_id, f.video_id FROM face_identity i
            LEFT JOIN face_score s ON s.identity_id=i.id LEFT JOIN face f ON f.id=i.rep_face_id
            ORDER BY i.id"""):
        if blob is not None:
            feature = scoring_inputs.feature_values(blob, score, quality, personalizer.FEATURE_DIM)
            if feature is None:
                raise ValueError("invalid feature in frozen reference")
            for name, model in models.items():
                utilities[name][key] = scoring_inputs.predict(model, feature)
        if video not in videos:
            continue
        videos[video]["identities"] += 1
        if owner != key or source != video:
            unbound += 1
        elif aggregator.eligible(score, samples, quality):
            candidate = Candidate(key, samples, quality or 0.0, blob, tuple(times[video, key]))
            videos[video]["candidates"].append(candidate)
            base[key] = score
    scores = {"base": base}
    for name, values in utilities.items():
        scores[name] = dict(zip(values, personalizer.percentile_scores(list(values.values())).tolist()))
    reference = utilities["v20"]
    error = [abs(reference[i] - raw) for i, (raw, _) in published.items()]
    # 核对历史局部发布与完整重算的区别。百分位必须使用各自的参考全集。
    frozen = {i: score for i, (_, score) in published.items()}
    recalibrated = personalizer.percentile_scores([reference[i] for i in published])
    checks = {"unbound": unbound, "published": len(published), "full": len(reference), "raw_max_error": max(error, default=None),
              "percentile_matches": int(np.sum(recalibrated == list(frozen.values())))}
    return videos, scores, frozen, checks


def null_experiment(scores, policy):
    # 各样本量从同一经验分布抽分，候选顺序独立于分数。
    rng = np.random.default_rng(20261219)
    pool = np.asarray(list(scores.values()))
    result = {}
    for n in (3, 6, 12, 24, 48, 96):
        data = rng.choice(pool, (5000, n))
        raw = np.sort(data, axis=1)[:, -policy.topk:].mean(axis=1)
        fixed = np.sort(data[:, :policy.budget], axis=1)[:, -policy.topk:].mean(axis=1)
        result[str(n)] = {"legacy": float(raw.mean()), "fixed": float(fixed.mean())}
    return result


def evaluate(snapshot, candidate, version):
    database = snapshot / "sophos.db"
    manifest = json.loads((snapshot / "snapshot.json").read_text())
    if Path(str(database) + "-wal").exists() or file_hash(database) != manifest["database_sha256"]:
        raise ValueError("invalid frozen database")
    if manifest["model_version"] != "v20":
        raise ValueError("v20 reference required")
    for name, expected in manifest["model_files"].items():
        if Path(name).name != name or file_hash(snapshot / "models/personalizer" / name) != expected:
            raise ValueError("invalid reference model")
    models = {"v20": personalizer._load(snapshot / "models", "v20"),
              "s4": personalizer._load(candidate, version)}
    if models["s4"]["label_schema"] != preference_learning.BOUNDED_SCHEMA:
        raise ValueError("expected a frozen S4 candidate")
    policy = Policy.current()
    run_id = int(manifest["pointers"]["active_score_run_id"])
    db = sqlite3.connect(database.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        db.execute("PRAGMA query_only=ON")
        videos, scores, frozen, checks = load_inputs(db, models, run_id)
        stored = {i: (base, active) for i, base, active in db.execute(
            "SELECT video_id,base_final,personalized_final FROM video_score")}
    finally:
        db.close()
    if not scores["base"]:
        raise ValueError("no eligible video scores in snapshot")
    results = {name: {} for name in scores}
    stress = {name: {"duplicate_changed": 0, "duplicate_legacy_changed": 0,
                     "extra_changed": 0, "extra_legacy_changed": 0} for name in scores}
    stress_videos = 0
    conflicts = reordered = 0
    new_key = max(scores["base"], default=0) + 1
    historical = {}
    duplicates = affected = limited = 0
    checks.update(base_matches=0, active_matches=0,
                  recorded_base=sum(base is not None for base, _ in stored.values()),
                  recorded_active=sum(active is not None for _, active in stored.values()))
    for video, info in videos.items():
        candidates = info["candidates"]
        if not candidates or any(row.identity_id not in scores["v20"] for row in candidates):
            continue
        groups = person_groups(candidates, policy)
        reordered += groups != person_groups(list(reversed(candidates)), policy)
        by_id = {row.identity_id: row for row in candidates}
        for group in groups:
            if len(group) < 2:
                continue
            observed = sorted((t, key) for key in group for t in by_id[key].times)
            conflicts += sum(a != b and end - start <= policy.tolerance
                             for (start, a), (end, b) in zip(observed, observed[1:]))
        duplicates += len(candidates) - len(groups)
        affected += len(candidates) != len(groups)
        limited += len(groups) > policy.budget
        for name, values in scores.items():
            results[name][video] = variants(candidates, groups, values, policy)
        if len(groups) >= policy.budget:
            # 复制最可靠代表，另加一个证据较弱但分数极高的独立身份。
            original = by_id[groups[0][0]]
            end = max((t for row in candidates for t in row.times if t is not None), default=0)
            copy = Candidate(new_key, 1, 0.35, original.embedding, (end + policy.tolerance + 1,))
            extra = Candidate(new_key + 1, 1, 0.35, None, (end + policy.tolerance + 2,))
            duplicate_groups = person_groups(candidates + [copy], policy)
            extra_groups = person_groups(candidates + [extra], policy)
            stress_videos += 1
            for name, values in scores.items():
                local = {row.identity_id: values[row.identity_id] for row in candidates}
                local[new_key] = local[original.identity_id]
                local[new_key + 1] = 99.99
                for label, row, modified in (("duplicate", copy, duplicate_groups), ("extra", extra, extra_groups)):
                    fixed = top_mean(modified, local, policy)[0]
                    raw = sorted([values[r.identity_id] for r in candidates] + [local[row.identity_id]], reverse=True)
                    old = round(sum(raw[:policy.topk]) / policy.topk, 2)
                    stress[name][label + "_changed"] += fixed != results[name][video]["fixed"]
                    stress[name][label + "_legacy_changed"] += old != results[name][video]["legacy"]
        recorded = stored.get(video, (None, None))
        checks["base_matches"] += int(results["base"][video]["legacy"] == recorded[0])
        if all(row.identity_id in frozen for row in candidates):
            historical[video] = variants(candidates, groups, frozen, policy)
            checks["active_matches"] += int(historical[video]["legacy"] == recorded[1])
    if file_hash(database) != manifest["database_sha256"]:
        raise ValueError("source changed")
    return {"database_sha256": manifest["database_sha256"],
            "model_hashes": {name: model["model_hash"] for name, model in models.items()},
            "policy": asdict(policy), "checks": checks,
            "duplicates": duplicates, "affected": affected, "limited": limited,
            "conflicts": conflicts, "reordered": reordered,
            "stored": {"base": stored_correlations(videos, stored, 0),
                       "v20": stored_correlations(videos, stored, 1)},
            "stress_videos": stress_videos, "stress": stress,
            "fixed_hashes": {name: score_hash(rows) for name, rows in results.items()},
            "historical_run": metrics(videos, historical),
            "paths": {name: metrics(videos, rows) for name, rows in results.items()},
            "null_experiment": {name: null_experiment(values, policy) for name, values in scores.items()}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--candidate-models", type=Path, required=True)
    parser.add_argument("--candidate-version", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = evaluate(args.snapshot, args.candidate_models, args.candidate_version)
    body = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(body + "\n")
    print(json.dumps(report["checks"]))
