"""预登记的双基线发布检验；合法评估本身不构成更新许可。"""
from __future__ import annotations

import math

import numpy as np

from app.services import preference_learning, preference_protocol

PROTOCOL = "preference-release-v1"
MIN_PAIRS = 100
MIN_STRATUM_PAIRS = 20
MAX_PAIRS = 300
MIN_EFFECTIVE_GROUPS = 12
CONFIDENCE = 1 - 0.05 / 6
MAX_STRATUM_REGRESSION = 0.03
NEAR_GAP = 10.0
POLICY = {"protocol": PROTOCOL, "primary_metric": "explicit-pair-accuracy",
          "minimum_pairs": MIN_PAIRS, "minimum_stratum_pairs": MIN_STRATUM_PAIRS,
          "maximum_pairs": MAX_PAIRS, "minimum_effective_groups": MIN_EFFECTIVE_GROUPS,
          "simultaneous_comparisons": 6, "interval_confidence": CONFIDENCE,
          "maximum_stratum_regression": MAX_STRATUM_REGRESSION, "near_gap": NEAR_GAP,
          "overall_weight": 1.0, "strata_role": "noninferiority-safety-check",
          "expected_gain_is_not_a_release_threshold": True,
          "fresh_groups_may_be_consumed_once": True}


def pair_rows(batch: dict, candidate: np.ndarray | None = None,
              active: np.ndarray | None = None) -> tuple[list[dict], dict[int, int]]:
    batch = preference_learning.validate_batch(batch, allow_empty=True)
    if any(target not in (0, 0.5, 1) for target in batch["pairs"][:, 2]):
        raise ValueError("release requires explicit pair answers")
    if (len(batch["identity_ids"]) != len(batch["features"])
            or len(set(batch["identity_ids"])) != len(batch["identity_ids"])
            or len(batch["group_ids"]) != len(batch["identity_ids"])):
        raise ValueError("release cohort identifiers are inconsistent")
    groups = dict(zip(batch["identity_ids"], batch["group_ids"]))
    base_scores = batch.get("base_scores")
    if base_scores is None or len(base_scores) != len(batch["identity_ids"]):
        raise ValueError("release evaluation requires original non-imputed base scores")
    if candidate is not None and (len(candidate) != len(base_scores) or not np.isfinite(candidate).all()):
        raise ValueError("candidate predictions must cover the complete cohort")
    if active is not None and (len(active) != len(base_scores) or not np.isfinite(active).all()):
        raise ValueError("active predictions must cover the complete cohort")
    rows = []
    for left_position, right_position, target, _ in batch["pairs"]:
        if target == 0.5:
            continue
        left_index, right_index = int(left_position), int(right_position)
        left_base, right_base = base_scores[left_index], base_scores[right_index]
        if (left_base is None or right_base is None
                or not math.isfinite(left_base) or not math.isfinite(right_base)):
            raise ValueError("release comparison has a missing base score")
        expected_left = target == 1

        def correct(values):
            return bool(values[left_index] > values[right_index]) == expected_left if (
                values[left_index] != values[right_index]) else False

        base_correct = int(correct(base_scores))
        rows.append({"left": batch["identity_ids"][left_index],
                     "right": batch["identity_ids"][right_index],
                     "personal_correct": int(correct(candidate)) if candidate is not None else 0,
                     "base_correct": base_correct,
                     "active_correct": int(correct(active)) if active is not None else base_correct,
                     "stratum": "near" if abs(left_base - right_base) < NEAR_GAP else "far"})
    return rows, groups


def eligibility(batch: dict) -> dict:
    rows, groups = pair_rows(batch)
    reasons = ["too_many_pairs"] if len(rows) > MAX_PAIRS else []
    structure = {}
    for name in ("overall", "near", "far"):
        subset = rows if name == "overall" else [row for row in rows if row["stratum"] == name]
        stats = preference_protocol.paired_comparison(subset, groups, draws=100)
        structure[name] = {key: stats.get(key) for key in ("pairs", "clusters", "effective_clusters")}
        minimum = MIN_PAIRS if name == "overall" else MIN_STRATUM_PAIRS
        if stats["pairs"] < minimum:
            reasons.append(f"insufficient_{name}_pairs")
        if (stats.get("effective_clusters") or 0) < MIN_EFFECTIVE_GROUPS:
            reasons.append(f"insufficient_{name}_independent_groups")
    return {"eligible": not reasons, "reasons": reasons, "structure": structure}


def evaluate(batch: dict, candidate: np.ndarray, active: np.ndarray | None) -> dict:
    available = eligibility(batch)
    if not available["eligible"]:
        return {"decision": "keep_current", "policy": POLICY, **available, "comparisons": {}}
    rows, groups = pair_rows(batch, candidate, active)
    comparisons = {}
    reasons = []
    for reference, key in (("base", "base_correct"), ("active", "active_correct")):
        compared = [{**row, "base_correct": row[key]} for row in rows]
        comparisons[reference] = {}
        for stratum in ("overall", "near", "far"):
            chosen = compared if stratum == "overall" else [row for row in compared if row["stratum"] == stratum]
            result = preference_protocol.paired_comparison(chosen, groups, confidence=CONFIDENCE, draws=5000)
            comparisons[reference][stratum] = result
            interval = result["ci"]
            lower_limit = 0.0 if stratum == "overall" else -MAX_STRATUM_REGRESSION
            if interval is None or interval[0] <= lower_limit:
                reasons.append(f"{reference}_{stratum}_improvement_unproven")
    return {"decision": "ready" if not reasons else "keep_current", "policy": POLICY,
            "eligible": True, "reasons": reasons, "structure": available["structure"],
            "comparisons": comparisons,
            "accuracy": {name: sum(row[key] for row in rows) / len(rows)
                         for name, key in (("candidate", "personal_correct"),
                                           ("base", "base_correct"), ("active", "active_correct"))}}
