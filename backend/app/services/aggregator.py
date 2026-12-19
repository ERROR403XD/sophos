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


def eligible_by_video(session: Session, video_ids: list[int]) -> dict:
    """批量复核当前身份及代表帧归属。全量发布、滚动更新和排行共用。"""
    grouped = {video_id: [] for video_id in video_ids}
    rows = session.execute(
        select(FaceIdentity, FaceScore, Face.quality_score)
        .join(FaceScore, FaceScore.identity_id == FaceIdentity.id)
        .join(Face, (Face.id == FaceIdentity.rep_face_id)
              & (Face.video_id == FaceIdentity.video_id)
              & (Face.identity_id == FaceIdentity.id))
        .where(FaceIdentity.video_id.in_(video_ids))
        .order_by(FaceIdentity.id)
        .execution_options(populate_existing=True))
    for identity, score, quality in rows:
        if (scoring_inputs.valid_score(score.base_score) and identity.n_samples > 0
                and (quality is None or 0 <= quality <= 1)
                and (identity.n_samples >= 2 or (quality or 0.0) >= QUALITY_FLOOR)):
            grouped[identity.video_id].append((identity, score, quality))
    return grouped


def current_personal_scores(rows, publication) -> dict[int, float]:
    return {identity.id: score.personalized_score
            for identity, score, quality in rows
            if scoring_inputs.current_score(identity, score, quality, *publication)}


def summarize(rows, personal: dict[int, float]) -> dict:
    """基础、个人独立取 Top-K。个人分必须覆盖全部合格身份。"""
    topk = max(1, settings.topk)
    base_picked = sorted(rows, key=lambda row: row[1].base_score, reverse=True)[:topk]
    base = (round(sum(score.base_score for _, score, _ in base_picked) / len(base_picked), 2)
            if base_picked else None)
    scored = [row for row in rows if scoring_inputs.valid_score(
        personal.get(row[0].id), personal=True)]
    picked = base_picked
    personalized = None
    if scored and len(scored) == len(rows):
        picked = sorted(scored, key=lambda row: personal[row[0].id], reverse=True)[:topk]
        personalized = round(sum(personal[identity.id] for identity, _, _ in picked) / len(picked), 2)
    detail = [
        {"identity_id": identity.id, "base_score": score.base_score,
         "personalized_score": personal[identity.id] if personalized is not None else None,
         "n_samples": identity.n_samples}
        for identity, score, _ in picked
    ]
    return {"base": base, "personalized": personalized, "eligible": len(rows),
            "scored": len(scored), "detail": detail,
            "base_version": base_picked[0][1].base_model_version if base_picked else "none"}


def recompute_video(session: Session, video_id: int, commit: bool = True) -> dict:
    """重算单个视频。批量调用时由上层分块提交。"""
    session.flush()
    publication = scoring_inputs.verified_publication(session)
    active_model, run_id = publication
    rows = eligible_by_video(session, [video_id])[video_id]
    summary = summarize(rows, current_personal_scores(rows, publication))
    final = summary["personalized"] if active_model else summary["base"]
    row = session.get(VideoScore, video_id)
    if row is None:
        row = VideoScore(video_id=video_id)
        session.add(row)
    row.final_score = final
    row.base_final = summary["base"]
    row.personalized_final = summary["personalized"]
    row.identity_count = summary["eligible"]
    row.topk_detail = json.dumps(summary.pop("detail"), ensure_ascii=False, allow_nan=False)
    base_version = summary.pop("base_version")
    row.score_model_version = (
        f"pers:{active_model}:run:{run_id}" if row.personalized_final is not None else
        f"pending:{active_model}:run:{run_id}" if active_model else f"base:{base_version}")
    if commit:
        session.commit()
    return {"final": final, **summary}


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
