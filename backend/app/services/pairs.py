"""两两对比选对逻辑（M5，ADR-013；R4 人物优先，ADR-019）。

策略：
- diverse（R4 默认）：人物优先的多样化对比。排序原则（PLAN_v1.0.4 §13）：
  明显不同人物 > 不同视频 > 分数接近 > 随机抖动。"不同人物"是软判断——
  用 face_identity.mean_embedding 余弦 + 同帧共现估计 different_person_confidence，
  **只做抽样排序信号**：不写库、不产生人物关系、不触发跨视频合并，也
  不永久禁止跨视频同演员 pair（候选不足时自然作为 fallback 出现）。
- similar：保留 base_score 接近优先（band 默认 10）的主要语义，仅在相近
  候选内轻度偏向明显不同人物。
- random：任意未对比过的对（只排除完全相同的已比对）。
- 已对比过的对不重复出现；全部对比完返回 None（前端提示"暂无可对比的面容"）。
"""
from __future__ import annotations

import random

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Face, FaceIdentity, FaceScore, PairComparison

DEFAULT_BAND = 10.0
DEFAULT_JITTER = 5.0  # diverse 同层内分数抖动上限（分），提供少量随机性

# different_person_confidence 档位（不落库）：同帧共现 > embedding 明显不同
# > 证据不足 > embedding 很接近（很可能是同一人/极相似，跨视频同人降级语义）
_CONF_COOCCUR = 1.0
_CONF_CLEARLY_DIFFERENT = 0.9
_CONF_UNKNOWN = 0.5
_CONF_LIKELY_SAME = 0.1


def _identity_rows(session: Session) -> dict[int, dict]:
    """id -> {id, video_id, mean_embedding(np|None), score}。score 取个性化分优先。"""
    rows = session.execute(
        select(FaceIdentity.id, FaceIdentity.video_id, FaceIdentity.mean_embedding,
               FaceScore.base_score, FaceScore.personalized_score)
        .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id)
    ).all()
    return {iid: {"id": iid, "video_id": vid, "mean_embedding": emb,
                  "score": pers if pers is not None else base}
            for iid, vid, emb, base, pers in rows}


def _compared_pairs(session: Session) -> set[frozenset]:
    rows = session.execute(
        select(PairComparison.winner_identity_id, PairComparison.loser_identity_id)
    ).all()
    return {frozenset((w, l)) for w, l in rows}


def _cooccur_pairs(session: Session, tolerance: float) -> set[frozenset]:
    """同帧共现的 identity 对（同 video 内样本时间差 ≤ tolerance）。

    同框出现 = 几乎必为不同人，是比 embedding 更直接的"不同人物"证据
    （PLAN §14）。按时间排序后滑窗，避免全量两两比较。
    """
    rows = session.execute(
        select(Face.video_id, Face.identity_id, Face.timestamp_sec)
        .where(Face.timestamp_sec.is_not(None))
    ).all()
    by_video: dict[int, list[tuple[float, int]]] = {}
    for vid, iid, ts in rows:
        by_video.setdefault(vid, []).append((float(ts), iid))
    co: set[frozenset] = set()
    for items in by_video.values():
        items.sort()
        for k, (t1, i1) in enumerate(items):
            for t2, i2 in items[k + 1:]:
                if t2 - t1 > tolerance:
                    break
                if i1 != i2:
                    co.add(frozenset((i1, i2)))
    return co


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
    if na < 1e-9 or nb < 1e-9:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


def _different_person_confidence(row_a: dict, row_b: dict,
                                 cooccur: set[frozenset],
                                 sim_clearly_different: float,
                                 sim_likely_same: float) -> float:
    """估计两个 identity 是不同人的置信度（0~1，仅用于排序，不落库）。"""
    key = frozenset((row_a["id"], row_b["id"]))
    if key in cooccur:
        return _CONF_COOCCUR
    ea, eb = row_a["mean_embedding"], row_b["mean_embedding"]
    if ea is None or eb is None:
        return _CONF_UNKNOWN
    sim = _cosine(np.frombuffer(ea, dtype=np.float32),
                  np.frombuffer(eb, dtype=np.float32))
    if sim <= sim_clearly_different:
        return _CONF_CLEARLY_DIFFERENT
    if sim >= sim_likely_same:
        return _CONF_LIKELY_SAME
    return _CONF_UNKNOWN


def _pick_diverse(session: Session, max_tries: int) -> tuple[int, int] | None:
    from app.config import settings

    rows = _identity_rows(session)
    ids = list(rows)
    if len(ids) < 2:
        return None
    compared = _compared_pairs(session)
    if len(compared) >= len(ids) * (len(ids) - 1) // 2:
        return None

    cooccur = _cooccur_pairs(session, settings.merge_cooccur_tolerance_sec)

    # Tier A = 明确不同人物；Tier B = 人物证据不足但不同视频；
    # Tier C = 其余（通常是同视频且无明确不同人物证据）。
    # 注意：不能把 UNKNOWN 的 confidence 数值直接排在 video 差异之前，
    # 否则"同视频未知"会错误压过"跨视频疑似同人"，违背 PLAN §11 的 fallback 语义。
    candidates: list[tuple[int, int, float, float, int, int]] = []
    for x in range(len(ids)):
        for y in range(x + 1, len(ids)):
            a, b = ids[x], ids[y]
            if frozenset((a, b)) in compared:
                continue
            ra, rb = rows[a], rows[b]
            conf = _different_person_confidence(
                ra, rb, cooccur,
                settings.pair_sim_clearly_different,
                settings.pair_sim_likely_same)
            clearly_different = conf >= _CONF_CLEARLY_DIFFERENT
            different_video = ra["video_id"] != rb["video_id"]
            if clearly_different:
                tier = 0  # Tier A：明确不同人物（同帧或 embedding 明显不同）
                video_tier = 0
            elif different_video:
                tier = 1  # Tier B：人物证据不足时，不同视频优先
                video_tier = 0
            else:
                tier = 2  # Tier C：剩余未比较组合
                video_tier = 1
            sa, sb = ra["score"], rb["score"]
            score_diff = (abs(sa - sb) if sa is not None and sb is not None
                          else float("inf"))
            # Tier A 内仍保留 confidence 次序；B/C 内 video tier 已由层级表达，
            # 之后只按分数接近与少量抖动，避免跨视频疑似同人被永久排除。
            confidence_key = -conf if tier == 0 else 0.0
            candidates.append((tier, video_tier, confidence_key,
                               score_diff + random.uniform(0, DEFAULT_JITTER),
                               a, b))
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][4], candidates[0][5]


def pick_pair(session: Session, strategy: str = "similar",
              band: float = DEFAULT_BAND, max_tries: int = 300) -> tuple[int, int] | None:
    if strategy == "diverse":
        return _pick_diverse(session, max_tries)

    from app.config import settings

    rows = _identity_rows(session)
    scores = {iid: row["score"] for iid, row in rows.items()}
    ids = list(scores.keys())
    if len(ids) < 2:
        return None
    compared = _compared_pairs(session)

    # 已全对比过 → 无对可选
    total_possible = len(ids) * (len(ids) - 1) // 2
    if len(compared) >= total_possible:
        return None

    cooccur = (_cooccur_pairs(session, settings.merge_cooccur_tolerance_sec)
               if strategy == "similar" else set())

    # similar 轻度人物偏好（R4 §18）：band 内先找"明显不同人物"的对；
    # 找不到再退回原语义（band 内任意未对比对）
    fallback: tuple[int, int] | None = None
    for _ in range(max_tries):
        a, b = random.sample(ids, 2)
        if frozenset((a, b)) in compared:
            continue
        if strategy == "similar":
            sa, sb = scores.get(a), scores.get(b)
            if sa is not None and sb is not None and abs(sa - sb) > band:
                continue
            conf = _different_person_confidence(
                rows[a], rows[b], cooccur,
                settings.pair_sim_clearly_different,
                settings.pair_sim_likely_same)
            if conf >= _CONF_CLEARLY_DIFFERENT:
                return a, b
            if fallback is None:
                fallback = (a, b)
            continue
        return a, b

    if fallback is not None:
        return fallback

    # band 内找不到：放宽 similar 约束，取任意未对比对
    for _ in range(max_tries):
        a, b = random.sample(ids, 2)
        if frozenset((a, b)) not in compared:
            return a, b
    return None
