"""视频内关联去重和候选预算。候选选择只使用观测次数、代表帧质量和稳定编号。"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from app.config import settings


@dataclass(frozen=True)
class Policy:
    topk: int
    budget: int
    cosine: float
    tolerance: float

    @classmethod
    def current(cls) -> Policy:
        k = max(1, settings.topk)
        return cls(k, max(k, settings.video_candidate_budget),
                   settings.video_dedup_cosine, settings.merge_cooccur_tolerance_sec)

    def __post_init__(self):
        if (type(self.topk) is not int or type(self.budget) is not int
                or self.topk < 1 or self.budget < self.topk or not 0 < self.cosine <= 1
                or not math.isfinite(self.tolerance) or self.tolerance < 0):
            raise ValueError("invalid video aggregation policy")


@dataclass(frozen=True)
class Candidate:
    identity_id: int
    samples: int
    quality: float
    embedding: bytes | None
    times: tuple[float | None, ...]

    def priority(self):
        return -self.samples, -self.quality, self.identity_id

    def vector(self) -> np.ndarray | None:
        # 缺少完整共现证据时单独保留，不能只检查代表帧。
        if (not self.embedding or len(self.embedding) != 512 * 4 or not self.times
                or len(self.times) != self.samples
                or any(t is None or not math.isfinite(t) or t < 0 for t in self.times)):
            return None
        vector = np.frombuffer(self.embedding, dtype=np.float32).astype(np.float64)
        if not np.isfinite(vector).all():
            return None
        norm = np.linalg.norm(vector)
        return vector / norm if norm > 1e-9 else None


def _overlap(first, second, tolerance):
    # 两边已排序。长视频上避免逐帧做笛卡尔积。
    i = j = 0
    while i < len(first) and j < len(second):
        gap = first[i] - second[j]
        if abs(gap) <= tolerance:
            return True
        if gap < 0:
            i += 1
        else:
            j += 1
    return False


def person_groups(candidates: list[Candidate], policy: Policy) -> list[list[int]]:
    """按可靠性排序，每组首项为代表。新成员须与全组相似且无同框冲突。"""
    ordered = sorted(candidates, key=Candidate.priority)
    if len(ordered) < 2:
        return [[row.identity_id] for row in ordered]
    vectors = {}
    timestamps = {}
    for row in ordered:
        vector = row.vector()
        if vector is not None:
            vectors[row.identity_id] = vector
            timestamps[row.identity_id] = sorted(row.times)
    if len(vectors) < 2:
        return [[row.identity_id] for row in ordered]
    indices = {identifier: i for i, identifier in enumerate(vectors)}
    units = np.stack(list(vectors.values()))
    groups = []
    membership = {}
    for row in ordered:
        identifier = row.identity_id
        if identifier not in indices:
            groups.append([identifier])
            continue
        index = indices[identifier]
        # 每次只与排在前面的候选比较，避免长视频构造完整的平方矩阵。
        similarities = units[:index] @ units[index]
        neighbors = np.flatnonzero(similarities >= policy.cosine)
        for group_index in sorted({membership[int(n)] for n in neighbors}):
            group = groups[group_index]
            if all(similarities[indices[other]] >= policy.cosine
                   and not _overlap(timestamps[identifier], timestamps[other], policy.tolerance)
                   for other in group):
                group.append(identifier)
                membership[index] = group_index
                break
        else:
            membership[index] = len(groups)
            groups.append([identifier])
    return groups


def top_mean(groups: list[list[int]], scores: dict[int, float], policy: Policy):
    """先按证据确定候选预算，再由每条评分路径独立选 Top-K。"""
    candidates = [group[0] for group in groups[:policy.budget]]
    selected = sorted(candidates, key=lambda key: (-scores[key], key))[:policy.topk]
    if not selected:
        return None, []
    return round(sum(scores[key] for key in selected) / len(selected), 2), selected
