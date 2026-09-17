"""diverse pair 策略测试（R4，ADR-019；PLAN_v1.0.4 §10-§19、T5）。

覆盖：明显不同人物优先 / 同帧人物优先 / 人物证据不足时跨视频优先 /
跨视频同演员仍允许 fallback / score 接近仅为次级条件 / 已比较排除 /
候选耗尽 → NO_PAIR。embedding 均为合成向量（cosine 可控）。
"""
import numpy as np

from app.db.models import Face, FaceIdentity, FaceScore, PairComparison
from app.services.pairs import pick_pair


def _emb(*components) -> np.ndarray:
    v = np.asarray(components, dtype=np.float32)
    return v / np.linalg.norm(v)


E_X = _emb(1, 0, 0)
E_Y = _emb(0, 1, 0)
E_Z = _emb(0, 0, 1)
E_XY = _emb(1, 1, 0)  # 与 X/Y 均 45°（cos 0.707 ≥ likely_same → 同演员语义）


def _identity(db, video_id, emb=None, score=None) -> int:
    ident = FaceIdentity(video_id=video_id, n_samples=2)
    if emb is not None:
        ident.mean_embedding = emb.tobytes()
    db.add(ident)
    db.flush()
    if score is not None:
        db.add(FaceScore(identity_id=ident.id, base_score=score,
                         base_model_version="t"))
    db.commit()
    return ident.id


def _face(db, video_id, identity_id, ts) -> None:
    db.add(Face(video_id=video_id, identity_id=identity_id, timestamp_sec=ts))
    db.commit()


def test_diverse_prefers_clearly_different_people(db):
    """Tier A：embedding 明显不同（正交）优先于跨视频高相似（同演员）。"""
    a = _identity(db, 1, emb=E_X, score=50)        # video 1
    b = _identity(db, 2, emb=E_Y, score=80)        # video 2，与 a 正交
    c = _identity(db, 3, emb=E_XY, score=50)       # video 3，与 a/b 都 cos 0.707
    for _ in range(20):
        pair = pick_pair(db, strategy="diverse")
        assert frozenset(pair) == frozenset((a, b))


def test_diverse_cooccurrence_wins_over_embedding(db):
    """同帧共现 = 最高置信不同人物：即使两组 embedding 很像也优先推。"""
    a = _identity(db, 1, emb=E_X, score=50)
    b = _identity(db, 1, emb=_emb(0.92, 0.392, 0), score=55)  # 同视频，cos≈0.92（像）
    c = _identity(db, 2, emb=E_Y, score=50)                    # 跨视频，与 a 正交
    _face(db, 1, a, 4.0)
    _face(db, 1, b, 4.0)  # 同帧共现
    for _ in range(20):
        pair = pick_pair(db, strategy="diverse")
        assert frozenset(pair) == frozenset((a, b))


def test_diverse_cross_video_when_evidence_unknown(db):
    """人物证据不足（无 embedding、无共现）→ 优先跨视频，其次才同视频。"""
    a = _identity(db, 1)  # video 1，无 embedding
    b = _identity(db, 1)  # video 1
    c = _identity(db, 2)  # video 2
    for _ in range(20):
        pair = pick_pair(db, strategy="diverse")
        assert c in pair          # 跨视频对（a,c)/(b,c) 优先
        assert set(pair) != {a, b}


def test_diverse_cross_video_unknown_beats_same_video_unknown(db):
    """Tier B：证据未知时，跨视频 pair 必须压过同视频未知 pair。"""
    a = _identity(db, 1, score=50)
    b = _identity(db, 1, score=51)
    c = _identity(db, 2, score=99)
    assert c in pick_pair(db, strategy="diverse")


def test_diverse_cross_video_same_person_still_fallback(db):
    """跨视频同演员（高相似）不被禁止：候选耗尽后仍可被选中（PLAN §9）。"""
    a = _identity(db, 1, emb=E_X, score=50)
    b = _identity(db, 2, emb=E_X, score=52)   # 跨视频同演员 cos 1
    c = _identity(db, 3, emb=E_Y, score=50)
    db.add(PairComparison(winner_identity_id=a, loser_identity_id=c))
    db.add(PairComparison(winner_identity_id=b, loser_identity_id=c))
    db.commit()
    assert frozenset(pick_pair(db, strategy="diverse")) == frozenset((a, b))


def test_diverse_score_diff_is_secondary(db):
    """同层（Tier A）内优先分差小的；跨层时人物置信度压倒分差。"""
    a = _identity(db, 1, emb=E_X, score=50)
    b = _identity(db, 2, emb=E_Y, score=80)   # 与 a 正交，分差 30
    c = _identity(db, 3, emb=E_Z, score=52)   # 与 a/b 均正交，分差 2
    for _ in range(20):
        assert frozenset(pick_pair(db, strategy="diverse")) == frozenset((a, c))

    # 同帧共现对（conf 1.0）即使分差 100 也压过 Tier A 的分差 2 对
    d = _identity(db, 4, emb=E_X, score=50)
    e = _identity(db, 4, emb=E_Y, score=150)
    _face(db, 4, d, 2.0)
    _face(db, 4, e, 2.1)
    for _ in range(20):
        assert frozenset(pick_pair(db, strategy="diverse")) == frozenset((d, e))


def test_diverse_excludes_compared_then_none(db):
    """已比较对排除；全部对比完 → None（API 层转 NO_PAIR 404）。"""
    a = _identity(db, 1, emb=E_X, score=50)
    b = _identity(db, 2, emb=E_Y, score=80)
    c = _identity(db, 3, emb=E_XY, score=50)
    seen = []
    while True:
        pair = pick_pair(db, strategy="diverse")
        assert pair is not None
        w, l = pair
        db.add(PairComparison(winner_identity_id=w, loser_identity_id=l))
        db.commit()
        seen.append(frozenset(pair))
        if len(seen) == 3:
            break
    assert len(set(seen)) == 3  # 无重复
    assert pick_pair(db, strategy="diverse") is None


def test_diverse_pair_api_default_and_no_pair(client, db):
    """API 默认策略即 diverse；耗尽后 404 NO_PAIR；非法策略 400。"""
    ids = []
    for vid, emb in ((1, E_X), (2, E_Y), (3, E_XY)):
        ident = FaceIdentity(video_id=vid, n_samples=1, mean_embedding=emb.tobytes())
        db.add(ident)
        db.commit()
        ids.append(ident.id)

    r = client.get("/api/faces/pair")  # 不带 strategy 参数
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"a", "b"}

    # 记满 3 对 → NO_PAIR
    for w, l in ((ids[0], ids[1]), (ids[0], ids[2]), (ids[1], ids[2])):
        client.post("/api/faces/pair/compare", json={"winner_id": w, "loser_id": l})
    r = client.get("/api/faces/pair?strategy=diverse")
    assert r.status_code == 404
    assert r.json()["code"] == "NO_PAIR"

    assert client.get("/api/faces/pair?strategy=bad").status_code == 400
