"""聚类测试（M3）：合成 embedding 两组分离 → 恰好两簇；单样本自成一组。"""
import numpy as np

from app.services.clustering import cluster_embeddings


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
