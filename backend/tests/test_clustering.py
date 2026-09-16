"""聚类测试（M3）：合成 embedding 两组分离 → 恰好两簇；单样本自成一组。
R1(P3) 追加：合并 pass（组间余弦二次合并）。"""
import numpy as np

from app.services.clustering import cluster_embeddings, merge_groups


def _cluster(direction, n, seed):
    rng = np.random.default_rng(seed)
    e = np.tile(np.asarray(direction, dtype=np.float32), (n, 1)) \
        + rng.normal(0, 0.02, (n, len(direction))).astype(np.float32)
    return e / np.linalg.norm(e, axis=1, keepdims=True)


def test_two_tight_clusters():
    a = _cluster([1, 0, 0, 0], 5, seed=1)
    b = _cluster([0, 1, 0, 0], 4, seed=2)
    embs = np.vstack([a, b])
    groups = cluster_embeddings(embs, threshold=0.68)
    assert len(groups) == 2
    flat = sorted(i for g in groups for i in g)
    assert flat == list(range(9))
    label = {}
    for gi, g in enumerate(groups):
        for i in g:
            label[i] = gi
    assert len({label[i] for i in range(5)}) == 1      # a 组内同簇
    assert len({label[i] for i in range(5, 9)}) == 1   # b 组内同簇
    assert label[0] != label[5]                        # 两组互斥


def test_single_and_empty():
    assert cluster_embeddings(np.zeros((0, 8), dtype=np.float32)) == []
    g = cluster_embeddings(np.array([[1.0, 0, 0, 0]], dtype=np.float32))
    assert g == [[0]]


def test_threshold_splits_loose_cluster():
    # 同方向但噪声较大：高阈值应分裂成多组
    rng = np.random.default_rng(3)
    base = np.array([1, 0, 0, 0], dtype=np.float32)
    e = base[None, :] + rng.normal(0, 0.35, (8, 4)).astype(np.float32)
    e /= np.linalg.norm(e, axis=1, keepdims=True)
    groups = cluster_embeddings(e, threshold=0.995)
    assert len(groups) >= 2


# ---------------- R1(P3)：合并 pass ----------------

def test_merge_groups_fuses_fragments():
    """同人碎片组（组均值互相 ≥0.78）合并为 1 组，样本并集保留。"""
    a = _cluster([1, 0, 0, 0], 3, seed=11)
    b = _cluster([0.93, 0.36, 0, 0], 2, seed=12)   # 与 a 方向余弦 ≈0.93
    c = _cluster([0, 0, 1, 0], 3, seed=13)         # 异人（正交）
    embs = np.vstack([a, b, c])
    fragments = [[0, 1, 2], [3, 4], [5, 6, 7]]
    merged = merge_groups(embs, fragments, threshold=0.78)
    assert len(merged) == 2                        # a+b 并组，c 独立
    flat = sorted(i for g in merged for i in g)
    assert flat == list(range(8))                  # 样本并集不丢
    ab = next(g for g in merged if 0 in g)
    assert set(ab) == {0, 1, 2, 3, 4}


def test_merge_groups_keeps_distinct_identities():
    """正交方向（余弦≈0）不合并。"""
    a = _cluster([1, 0, 0, 0], 2, seed=21)
    b = _cluster([0, 1, 0, 0], 2, seed=22)
    merged = merge_groups(np.vstack([a, b]), [[0, 1], [2, 3]], threshold=0.78)
    assert sorted(merged) == [[0, 1], [2, 3]]


def test_merge_groups_idempotent_and_empty():
    embs = np.array([[1.0, 0], [0.99, 0.01]], dtype=np.float32)
    embs /= np.linalg.norm(embs, axis=1, keepdims=True)
    once = merge_groups(embs, [[0], [1]], threshold=0.78)
    again = merge_groups(embs, once, threshold=0.78)
    assert once == again == [[0, 1]]
    assert merge_groups(np.zeros((0, 4), dtype=np.float32), []) == []
