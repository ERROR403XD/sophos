"""视频内人脸聚类（M3 实现）。

设计（docs/ARCHITECTURE.md §3.2、ADR-007）：
- 单位：同一 video 内的女性人脸 embedding（MVP 不做跨视频合并）
- 算法：Chinese Whispers（余弦相似度 ≥ 阈值建边，随机序迭代分配邻居主流标签）；
  样本量小（单视频人脸数通常 <10³），实现简单、不过度链接（优于单链 union-find）
- 产出：分组（每组为样本下标），由调用方写 face_identity 并选代表帧
  （组内 quality_score 最高样本）
"""
from __future__ import annotations

import random

import numpy as np


def cosine_matrix(embs: np.ndarray) -> np.ndarray:
    """L2 归一化向量的余弦相似度矩阵（clip 到 [0,1] 只留正相似）。"""
    e = embs / np.maximum(1e-9, np.linalg.norm(embs, axis=1, keepdims=True))
    sim = e @ e.T
    return np.clip(sim, 0.0, 1.0)


def cluster_embeddings(embs: np.ndarray, threshold: float = 0.68,
                       iterations: int = 5, seed: int = 42) -> list[list[int]]:
    """返回分组列表（每组为 embs 的行下标）；单样本自成一组。"""
    n = len(embs)
    if n == 0:
        return []
    labels = list(range(n))
    if n == 1:
        return [labels]
    sim = cosine_matrix(np.asarray(embs, dtype=np.float32))
    neighbors = [np.where(sim[i] >= threshold)[0].tolist() for i in range(n)]
    rng = random.Random(seed)
    for _ in range(iterations):
        order = list(range(n))
        rng.shuffle(order)
        changed = False
        for i in order:
            nb = [j for j in neighbors[i] if j != i]
            if not nb:
                continue
            counts: dict[int, int] = {}
            for j in nb:
                counts[labels[j]] = counts.get(labels[j], 0) + 1
            best = max(counts.items(), key=lambda kv: (kv[1], -kv[0]))[0]
            if best != labels[i]:
                labels[i] = best
                changed = True
        if not changed:
            break
    groups: dict[int, list[int]] = {}
    for i, lb in enumerate(labels):
        groups.setdefault(lb, []).append(i)
    return [sorted(g) for g in groups.values()]


def merge_groups(embs: np.ndarray, groups: list[list[int]], threshold: float = 0.78,
                 max_rounds: int = 10) -> list[list[int]]:
    """聚类后合并 pass（R1/P3，ADR-014）：组间 mean_embedding 余弦 ≥ threshold 的组合并。

    同一人因侧脸/光线碎成多个 identity 的兜底。约定：
    - 只在**组均值级**贪心合并（非样本链式），显著高于聚类阈值（默认 0.78）防过合；
    - 每轮取相似度最高的一对合并（样本并集），合并后组均值变化 → 重算，迭代至无合并；
    - 阈值可配（SOPHOS_MERGE_THRESHOLD），过合风险靠人工抽检把关。
    """
    merged = [list(g) for g in groups]
    if len(merged) <= 1:
        return merged
    E = np.asarray(embs, dtype=np.float32)
    for _ in range(max_rounds):
        means = np.stack([E[g].mean(axis=0) for g in merged])
        sim = cosine_matrix(means)
        n = len(merged)
        best_i, best_j, best_s = -1, -1, threshold
        for i in range(n):
            for j in range(i + 1, n):
                if sim[i, j] > best_s:
                    best_s, best_i, best_j = float(sim[i, j]), i, j
        if best_i < 0:
            break
        merged[best_i] = merged[best_i] + merged[best_j]
        del merged[best_j]
    return [sorted(g) for g in merged]
