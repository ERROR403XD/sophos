"""视频综合分。合格身份先做同框约束去重，再按固定预算独立聚合基础和个人分。"""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Face, FaceIdentity, FaceScore, ScoreRun, VideoScore
from app.services import scoring_inputs
from app.services.video_ranking import Candidate, Policy, person_groups, top_mean

QUALITY_FLOOR = 0.35  # 代表帧质量下限（低于此且样本数<2 的面容视为路人/误检）
VERSION = "person-budget-topk-v5"


def version(policy: Policy) -> str:
    return VERSION + ":" + json.dumps(asdict(policy), sort_keys=True, separators=(",", ":"))


def publication_policy(session: Session, publication) -> Policy | None:
    """历史发布仍按当时的身份 Top-K 复核。新版快照固定预算和去重参数。"""
    _, run_id = publication
    if run_id is None:
        return Policy.current()
    run = session.get(ScoreRun, run_id)
    return parse_policy(run.aggregation_version) if run else None


def parse_policy(value: str) -> Policy | None:
    if value.startswith(VERSION + ":"):
        return Policy(**json.loads(value.split(":", 1)[1]))
    return None


def eligible(base, samples, quality) -> bool:
    return (scoring_inputs.valid_score(base) and samples > 0
            and (quality is None or 0 <= quality <= 1)
            and (samples >= 2 or (quality or 0.0) >= QUALITY_FLOOR))


def eligible_by_video(session: Session, video_ids: list[int], *, load_times: bool = True) -> dict:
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
        if eligible(score.base_score, identity.n_samples, quality):
            grouped[identity.video_id].append((identity, score, quality))
    times = defaultdict(list)
    multiple = [video_id for video_id, items in grouped.items() if len(items) > 1]
    if load_times and multiple:
        for video_id, identifier, timestamp in session.execute(
                select(Face.video_id, Face.identity_id, Face.timestamp_sec)
                .where(Face.video_id.in_(multiple), Face.identity_id.is_not(None))):
            times[video_id, identifier].append(timestamp)
    return {video_id: [(identity, score, quality, tuple(times.get((video_id, identity.id), ())))
                       for identity, score, quality in items] for video_id, items in grouped.items()}


def current_personal_scores(rows, publication) -> dict[int, float]:
    return {identity.id: score.personalized_score
            for identity, score, quality, _ in rows
            if scoring_inputs.current_score(identity, score, quality, *publication)}


def summarize(rows, personal: dict[int, float], policy: Policy | None) -> dict:
    """完整性按全部合格身份检查，不能通过截断或去重隐藏缺失分数。"""
    base_scores = {identity.id: score.base_score for identity, score, _, _ in rows}
    by_id = {row[0].id: row for row in rows}
    if policy is None:
        current = Policy.current()
        policy = Policy(current.topk, max(current.topk, len(rows)), current.cosine, current.tolerance)
        groups = [[identifier] for identifier in base_scores]
    else:
        candidates = [Candidate(identity.id, identity.n_samples, quality or 0.0,
                                identity.mean_embedding, times)
                      for identity, _, quality, times in rows]
        groups = person_groups(candidates, policy)
    base, base_picked = top_mean(groups, base_scores, policy)
    scored = sum(scoring_inputs.valid_score(personal.get(key), personal=True) for key in by_id)
    picked = base_picked
    personalized = None
    if scored and scored == len(rows):
        personalized, picked = top_mean(groups, personal, policy)
    members = {group[0]: group for group in groups}
    detail = [
        {"identity_id": key, "base_score": base_scores[key],
         "personalized_score": personal[key] if personalized is not None else None,
         "n_samples": by_id[key][0].n_samples, "group_identity_ids": members[key],
         "person_count": len(groups), "candidate_count": min(len(groups), policy.budget)}
        for key in picked
    ]
    return {"base": base, "personalized": personalized, "eligible": len(rows),
            "scored": scored, "detail": detail, "person_count": len(groups),
            "candidate_count": min(len(groups), policy.budget),
            "base_version": by_id[base_picked[0]][1].base_model_version if base_picked else "none"}


def recompute_video(session: Session, video_id: int, commit: bool = True) -> dict:
    """重算单个视频。批量调用时由上层分块提交。"""
    session.flush()
    publication = scoring_inputs.verified_publication(session)
    active_model, run_id = publication
    policy = publication_policy(session, publication)
    rows = eligible_by_video(session, [video_id], load_times=policy is not None)[video_id]
    summary = summarize(rows, current_personal_scores(rows, publication), policy)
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
