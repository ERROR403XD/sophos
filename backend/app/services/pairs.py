"""两两对比选对逻辑（M5，ADR-013）。

策略：
- similar（默认）：随机尝试未对比过的对，且优先 |分差| <= band（默认 10），
  分数取 personalized_score 优先、回退 base_score；两者都缺的 identity 视为无分。
- random：任意未对比过的对。
- 已对比过的对不重复出现；全部对比完返回 None（前端提示"暂无可对比的面容"）。
"""
from __future__ import annotations

import random

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import FaceIdentity, FaceScore, PairComparison

DEFAULT_BAND = 10.0


def _identity_scores(session: Session) -> dict[int, float | None]:
    rows = session.execute(
        select(FaceIdentity.id, FaceScore.base_score, FaceScore.personalized_score)
        .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id)
    ).all()
    return {iid: (pers if pers is not None else base)
            for iid, base, pers in rows}


def _compared_pairs(session: Session) -> set[frozenset]:
    rows = session.execute(
        select(PairComparison.winner_identity_id, PairComparison.loser_identity_id)
    ).all()
    return {frozenset((w, l)) for w, l in rows}


def pick_pair(session: Session, strategy: str = "similar",
              band: float = DEFAULT_BAND, max_tries: int = 300) -> tuple[int, int] | None:
    scores = _identity_scores(session)
    ids = list(scores.keys())
    if len(ids) < 2:
        return None
    compared = _compared_pairs(session)

    # 已全对比过 → 无对可选
    total_possible = len(ids) * (len(ids) - 1) // 2
    if len(compared) >= total_possible:
        return None

    for _ in range(max_tries):
        a, b = random.sample(ids, 2)
        if frozenset((a, b)) in compared:
            continue
        if strategy == "similar":
            sa, sb = scores.get(a), scores.get(b)
            if sa is not None and sb is not None and abs(sa - sb) > band:
                continue
        return a, b

    # band 内找不到：放宽 similar 约束，取任意未对比对
    for _ in range(max_tries):
        a, b = random.sample(ids, 2)
        if frozenset((a, b)) not in compared:
            return a, b
    return None
