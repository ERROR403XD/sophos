"""视频综合分聚合与滚动更新（M4 实现）。

设计（docs/ARCHITECTURE.md §3.3/§3.4）：
- 聚合：启用个人模型后只发布完整个人分，未就绪为 null；未启用时用基础分
- *_final = mean(top-K identity 分数)，K=SOPHOS_TOPK 默认 3
- 路人过滤：identity 需满足 n_samples>=2 或代表帧质量分 >= QUALITY_FLOOR(0.35)
- 滚动更新触发点：视频处理完成（M4）、新评分/新模型启用（M6 接 dirty 重算）
"""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import Face, FaceIdentity, FaceScore, VideoScore
from app.services import scoring_inputs

QUALITY_FLOOR = 0.35  # 代表帧质量下限（低于此且样本数<2 的面容视为路人/误检）


def eligible_scores(session: Session, video_id: int,
                    active_model: str | None = None) -> tuple[
        list[tuple[FaceIdentity, FaceScore, float]],
        list[tuple[FaceIdentity, FaceScore, float]]]:
    """返回基础分与有效个人分各自排序后的合格面容。"""
    rows = session.execute(
        select(FaceIdentity, FaceScore, Face.quality_score)
        .join(FaceScore, FaceScore.identity_id == FaceIdentity.id)
        .outerjoin(Face, Face.id == FaceIdentity.rep_face_id)
        .where(FaceIdentity.video_id == video_id)
    ).all()
    eligible = [
        (identity, score, quality or 0.0)
        for identity, score, quality in rows
        if score.base_score is not None
        and (identity.n_samples >= 2 or (quality or 0.0) >= QUALITY_FLOOR)
    ]
    base_rows = list(eligible)
    _, run_id = scoring_inputs.active_publication(session)
    personal_rows = [
        (identity, score, quality) for identity, score, quality in eligible
        if scoring_inputs.current_score(identity, score, quality, active_model, run_id)
    ]
    base_rows.sort(key=lambda row: row[1].base_score or 0.0, reverse=True)
    personal_rows.sort(
        key=lambda row: row[1].personalized_score, reverse=True)
    return base_rows, personal_rows


def _active_model(session: Session) -> str | None:
    from app.db.models import KVSetting

    kv = session.get(KVSetting, "active_pers_model")
    if kv is None:
        return None
    try:
        active_model = json.loads(kv.value)
    except ValueError:
        return None
    return active_model if isinstance(active_model, str) else None


def recompute_video(session: Session, video_id: int, commit: bool = True) -> dict | None:
    """重算单个视频的综合分（滚动更新；无合格面容时写 null 并保留行）。

    commit=False 供 recompute_all 批量路径使用（分块统一提交，
    R5 大规模：数万视频逐条提交在网络盘上是分钟级放大）。
    """
    active_model, run_id = scoring_inputs.active_publication(session)
    base_eligible, personal_eligible = eligible_scores(
        session, video_id, active_model)
    topk = max(1, settings.topk)
    picked = personal_eligible[:topk]
    base_picked = base_eligible[:topk]

    base_vals = [score.base_score for _, score, _ in base_picked]
    base_final = round(sum(base_vals) / len(base_vals), 2) if base_vals else None
    pers_vals = [score.personalized_score for _, score, _ in picked]
    pers_final = round(sum(pers_vals) / len(pers_vals), 2) if pers_vals else None

    personal_complete = len(personal_eligible) == len(base_eligible)
    personal_usable = (pers_final is not None and active_model
                       and personal_complete)
    if not personal_usable:
        pers_final = None
    final = pers_final if active_model else base_final
    detail_rows = picked if personal_usable else base_picked

    detail = [
        {"identity_id": identity.id, "base_score": score.base_score,
         "personalized_score": score.personalized_score,
         "n_samples": identity.n_samples}
        for identity, score, _ in detail_rows
    ]
    row = session.get(VideoScore, video_id)
    if row is None:
        row = VideoScore(video_id=video_id)
        session.add(row)
    row.final_score = final
    row.base_final = base_final
    row.personalized_final = pers_final
    row.identity_count = len(base_eligible)
    row.topk_detail = json.dumps(detail, ensure_ascii=False)
    row.score_model_version = (
        f"pers:{active_model}:run:{run_id}" if personal_usable else
        f"pending:{active_model}:run:{run_id}" if active_model else
        f"base:{base_picked[0][1].base_model_version if base_picked else 'none'}")
    if commit:
        session.commit()
    return {"final": final, "base": base_final, "personalized": pers_final,
            "eligible": len(base_eligible), "scored": len(personal_eligible)}


def recompute_all(session: Session, chunk_size: int = 500,
                  progress_cb=None) -> int:
    """批量重算全部视频（模型启用/切换后调用）。

    R5 大规模：分块提交（每 chunk_size 个视频 commit 一次），避免数万
    视频的单个巨型事务；结果语义不变。
    R6：块间 sleep(0.02) 留读窗口（同 personalizer.apply_version——回滚
    日志模式下写提交的 EXCLUSIVE 锁不再连续挤占在线读请求）。
    R14：progress_cb(done, total) 每块回调（activate/deactivate 任务进度）。
    """
    import time as _time

    video_ids = session.execute(select(FaceIdentity.video_id).distinct()).scalars().all()
    total = len(video_ids)
    n = 0
    for vid in video_ids:
        recompute_video(session, vid, commit=False)
        n += 1
        if n % max(1, chunk_size) == 0:
            session.commit()
            _time.sleep(0.02)
            if progress_cb:
                progress_cb(n, total)
    session.commit()
    if progress_cb:
        progress_cb(n, total)
    return n
