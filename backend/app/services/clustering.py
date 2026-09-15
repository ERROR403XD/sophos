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
