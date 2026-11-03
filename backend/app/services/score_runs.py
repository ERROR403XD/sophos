"""H05 minimal immutable score-run construction and activation."""
from __future__ import annotations

import hashlib
import json
import math
import time
from pathlib import Path

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (
    Face,
    FaceIdentity,
    FaceScore,
    IdentityScoreRun,
    KVSetting,
    ScoreRun,
    VideoScore,
    VideoScoreRun,
)
from app.services import personalizer, scoring_inputs
from app.services.aggregator import QUALITY_FLOOR

ACTIVE_RUN_KEY = "active_score_run_id"
AGGREGATION_VERSION = "complete-personal-independent-topk-v3"
RANKING_VERSION = "average-rank-percentile-v2"
LEGACY_AGGREGATION_VERSION = "legacy-direct-fields-v1"
LEGACY_RANKING_VERSION = "legacy-published-values-v1"
LEGACY_SOURCE = "pre-score-run"
CHUNK_SIZE = 2000


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def active_run_id(session: Session) -> int | None:
    row = session.get(KVSetting, ACTIVE_RUN_KEY)
    if row is None:
        return None
    try:
        value = json.loads(row.value)
    except ValueError:
        return None
    return value if isinstance(value, int) else None


def _input_revision(session: Session) -> str:
    # 指纹覆盖实际输入值，不能用 count/max 代替内容版本。
    digest = hashlib.sha256(_json({"topk": settings.topk, "quality_floor": QUALITY_FLOOR}).encode())
    rows = session.execute(select(
        FaceIdentity.id, FaceIdentity.video_id, FaceIdentity.n_samples,
        FaceIdentity.rep_face_id, FaceIdentity.mean_embedding,
        FaceScore.base_score, FaceScore.base_model_version, Face.quality_score)
        .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id)
        .outerjoin(Face, Face.id == FaceIdentity.rep_face_id)
        .order_by(FaceIdentity.id)).yield_per(CHUNK_SIZE)
    for row in rows:
        values = list(row)
        values[4] = hashlib.sha256(values[4]).hexdigest() if values[4] is not None else None
        digest.update((_json(values) + "\n").encode())
    return "v2:" + digest.hexdigest()


def _model_contract(version: str, model: dict) -> dict:
    return {
        "model_version": version,
        "model_hash": model["model_hash"],
        "feature_schema": model["meta"].get("feature_schema"),
        "label_schema": model["meta"].get("label_schema"),
    }


def _fail(session: Session, run: ScoreRun, message: str) -> None:
    run.status = "failed"
    run.error = message
    session.commit()


def build_score_run(session: Session, models_dir: Path, version: str, *,
                    model: dict | None = None) -> ScoreRun:
    model = model or personalizer._load(models_dir, version)
    contract = _model_contract(version, model)
    expected_identities = session.execute(
        select(func.count()).select_from(FaceIdentity)
        .where(FaceIdentity.mean_embedding.is_not(None))).scalar_one()
    expected_videos = session.execute(
        select(func.count()).select_from(
            select(FaceIdentity.video_id).distinct().subquery())).scalar_one()
    run = ScoreRun(
        status="building", input_revision=_input_revision(session),
        aggregation_version=AGGREGATION_VERSION,
        ranking_version=RANKING_VERSION,
        expected_identities=expected_identities,
        expected_videos=expected_videos, **contract)
    session.add(run)
    session.commit()
    session.refresh(run)
    expected_identity_ids = _expected_identity_ids(session)
    expected_video_ids = set(session.execute(
        select(FaceIdentity.video_id).distinct()).scalars())

    try:
        rows = session.execute(
            select(FaceIdentity, FaceScore, Face.quality_score)
            .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id)
            .outerjoin(Face, Face.id == FaceIdentity.rep_face_id)
            .where(FaceIdentity.mean_embedding.is_not(None))
            .order_by(FaceIdentity.id)).all()
        ids: list[int] = []
        raws: list[float] = []
        revisions: list[str] = []
        for identity, score, quality in rows:
            feature = scoring_inputs.feature(identity, score, quality, len(model["w"]))
            if feature is None:
                raise ValueError(f"invalid features for identity {identity.id}")
            raw = scoring_inputs.predict(model, feature)
            ids.append(identity.id)
            raws.append(raw)
            revisions.append(scoring_inputs.revision(identity, score, quality))
        if len(ids) != expected_identities:
            raise ValueError("identity object set changed during building")
        if set(ids) != expected_identity_ids:
            raise ValueError("identity object set changed during building")
        scores = personalizer.percentile_scores(raws)
        for start in range(0, len(ids), CHUNK_SIZE):
            end = start + CHUNK_SIZE
            session.execute(sqlite_insert(IdentityScoreRun).values([
                {"run_id": run.id, "identity_id": identity_id,
                 "raw_score": raw, "score": float(score), "input_revision": input_revision}
                for identity_id, raw, score, input_revision in zip(
                    ids[start:end], raws[start:end], scores[start:end], revisions[start:end])]))
            session.commit()
        _validate_identity_run(session, run)
        if _expected_identity_ids(session) != expected_identity_ids:
            raise ValueError("identity object set changed during building")
        run.status = "validating"
        session.commit()
        _build_video_results(session, run)
        _validate_video_run(session, run)
        if set(session.execute(
                select(FaceIdentity.video_id).distinct()).scalars()) != expected_video_ids:
            raise ValueError("video object set changed during building")
        run.status = "ready"
        run.error = None
        run.result_summary = _result_summary(session, run)
        session.commit()
        return run
    except Exception as exc:
        _fail(session, run, str(exc))
        raise


def _expected_identity_ids(session: Session) -> set[int]:
    return set(
        session.execute(
            select(FaceIdentity.id)
            .where(FaceIdentity.mean_embedding.is_not(None))
        ).scalars()
    )


def _validate_identity_run(session: Session, run: ScoreRun) -> None:
    rows = session.execute(
        select(IdentityScoreRun.identity_id, IdentityScoreRun.raw_score,
               IdentityScoreRun.score)
        .where(IdentityScoreRun.run_id == run.id)).all()
    if len(rows) != run.expected_identities:
        raise ValueError("identity score count does not match fixed object set")
    identity_ids = [row[0] for row in rows]
    if len(set(identity_ids)) != len(identity_ids):
        raise ValueError("duplicate identity score in run")
    if any(not math.isfinite(row[1]) or not math.isfinite(row[2]) for row in rows):
        raise ValueError("non-finite identity score")
    if any(not 0.01 <= row[2] <= 99.99 for row in rows):
        raise ValueError("identity percentile is outside display contract")
    if set(identity_ids) != _expected_identity_ids(session):
        raise ValueError("identity object set changed during building")


def _build_video_results(session: Session, run: ScoreRun) -> None:
    score_map = dict(session.execute(
        select(IdentityScoreRun.identity_id, IdentityScoreRun.score)
        .where(IdentityScoreRun.run_id == run.id)).all())
    video_ids = session.execute(
        select(FaceIdentity.video_id).distinct()
        .order_by(FaceIdentity.video_id)).scalars().all()
    topk = max(1, settings.topk)
    for video_id in video_ids:
        rows = session.execute(
            select(FaceIdentity, FaceScore, Face.quality_score)
            .join(FaceScore, FaceScore.identity_id == FaceIdentity.id)
            .outerjoin(Face, Face.id == FaceIdentity.rep_face_id)
            .where(FaceIdentity.video_id == video_id)).all()
        eligible = [
            (identity, score, quality or 0.0)
            for identity, score, quality in rows
            if score.base_score is not None
            and (identity.n_samples >= 2 or (quality or 0.0) >= QUALITY_FLOOR)]
        base_rows = sorted(
            eligible, key=lambda row: row[1].base_score or 0.0, reverse=True)
        personal_rows = sorted(
            (row for row in eligible if score_map.get(row[0].id) is not None),
            key=lambda row: score_map[row[0].id], reverse=True)
        base_picked = base_rows[:topk]
        personal_picked = personal_rows[:topk]
        base_values = [score.base_score for _, score, _ in base_picked]
        personal_values = [score_map[identity.id] for identity, _, _ in personal_picked]
        base_final = (round(sum(base_values) / len(base_values), 2)
                      if base_values else None)
        personalized_final = (round(sum(personal_values) / len(personal_values), 2)
                              if personal_values else None)
        personal_complete = len(personal_rows) == len(base_rows)
        personal_usable = personalized_final is not None and personal_complete
        final = personalized_final if personal_usable else None
        if not personal_usable:
            personalized_final = None
        detail_rows = personal_picked if personal_usable else base_picked
        detail = [
            {"identity_id": identity.id, "base_score": score.base_score,
             "personalized_score": score_map.get(identity.id),
             "n_samples": identity.n_samples}
            for identity, score, _ in detail_rows]
        session.add(VideoScoreRun(
            run_id=run.id, video_id=video_id, final_score=final,
            base_final=base_final, personalized_final=personalized_final,
            eligible_count=len(base_rows), scored_count=len(personal_rows),
            detail=_json(detail)))
    session.commit()


def _validate_video_run(session: Session, run: ScoreRun) -> None:
    rows = session.execute(
        select(VideoScoreRun.video_id, VideoScoreRun.final_score,
               VideoScoreRun.base_final, VideoScoreRun.personalized_final,
               VideoScoreRun.scored_count, VideoScoreRun.eligible_count)
        .where(VideoScoreRun.run_id == run.id)).all()
    if len(rows) != run.expected_videos:
        raise ValueError("video score count does not match fixed object set")
    video_ids = [row[0] for row in rows]
    if len(set(video_ids)) != len(video_ids):
        raise ValueError("duplicate video score in run")
    for row in rows:
        values = [value for value in row[1:4] if value is not None]
        if any(not math.isfinite(value) for value in values):
            raise ValueError("non-finite video score")
        if row[4] > row[5]:
            raise ValueError("video scored count exceeds eligible count")
    expected = set(session.execute(
        select(FaceIdentity.video_id).distinct()).scalars())
    if set(video_ids) != expected:
        raise ValueError("video object set changed during building")


def _result_summary(session: Session, run: ScoreRun) -> str:
    identity_rows = session.execute(
        select(IdentityScoreRun.identity_id, IdentityScoreRun.raw_score,
               IdentityScoreRun.score)
        .where(IdentityScoreRun.run_id == run.id)
        .order_by(IdentityScoreRun.identity_id)).all()
    video_rows = session.execute(
        select(VideoScoreRun.video_id, VideoScoreRun.final_score)
        .where(VideoScoreRun.run_id == run.id)
        .order_by(VideoScoreRun.video_id)).all()
    return _json({
        "identity_count": len(identity_rows),
        "identity_hash": hashlib.sha256(_json([
            [row[0], format(row[1], ".12g"), format(row[2], ".12g")]
            for row in identity_rows]).encode()).hexdigest(),
        "video_count": len(video_rows),
        "video_hash": hashlib.sha256(_json([
            [row[0], None if row[1] is None else format(row[1], ".12g")]
            for row in video_rows]).encode()).hexdigest(),
    })


def _set_active_pers_model(session: Session, version: str | None) -> None:
    _set_kv(session, personalizer.ACTIVE_KEY, version)


def _set_active_run(session: Session, run_id: int | None) -> None:
    _set_kv(session, ACTIVE_RUN_KEY, run_id)


def _set_kv(session: Session, key: str, value: object) -> None:
    row = session.get(KVSetting, key)
    payload = _json(value)
    if row is None:
        session.add(KVSetting(key=key, value=payload))
    else:
        row.value = payload


def deactivate_active_run(session: Session) -> ScoreRun | None:
    run_id = active_run_id(session)
    run = session.get(ScoreRun, run_id) if run_id is not None else None
    if run is not None:
        run.status = "ready"
    _set_active_pers_model(session, None)
    _set_active_run(session, None)
    session.execute(update(FaceScore).values(
        personalized_score=None, pers_model_version=None,
        pers_run_id=None, pers_input_revision=None))
    session.flush()
    video_ids = session.execute(
        select(FaceIdentity.video_id).distinct()
        .order_by(FaceIdentity.video_id)).scalars().all()
    from app.services import aggregator
    for video_id in video_ids:
        aggregator.recompute_video(session, video_id, commit=False)
    session.commit()
    return run


def build_legacy_run(session: Session) -> ScoreRun | None:
    """Register current published fields as an explicit read-only legacy run."""
    if active_run_id(session) is not None:
        return session.get(ScoreRun, active_run_id(session))

    identity_rows = session.execute(
        select(FaceScore.id, FaceScore.identity_id, FaceScore.personalized_score)
        .order_by(FaceScore.identity_id)).all()
    video_rows = session.execute(select(VideoScore).order_by(VideoScore.video_id)).scalars().all()
    if not identity_rows and not video_rows:
        return None

    run = ScoreRun(
        status="active", model_version=personalizer.active_version(session),
        feature_schema=None, label_schema=None, input_revision=_input_revision(session),
        aggregation_version=LEGACY_AGGREGATION_VERSION,
        ranking_version=LEGACY_RANKING_VERSION,
        expected_identities=len(identity_rows), expected_videos=len(video_rows),
        missing_reason="legacy publication has no model contract or raw utility",
        result_summary=_json({
            "identity_count": len(identity_rows),
            "identity_hash": hashlib.sha256(_json([
                [row[1], None if row[2] is None else format(row[2], ".12g")]
                for row in identity_rows]).encode()).hexdigest(),
            "video_count": len(video_rows),
            "video_hash": hashlib.sha256(_json([
                [row.video_id, None if row.final_score is None else format(row.final_score, ".12g")]
                for row in video_rows]).encode()).hexdigest(),
        }), activated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    session.add(run)
    session.flush()
    for row in identity_rows:
        session.add(IdentityScoreRun(
            run_id=run.id, identity_id=row[1], raw_score=None, score=row[2]))
    for row in video_rows:
        detail = row.topk_detail
        try:
            parsed = json.loads(detail) if detail else []
            valid_detail = parsed if isinstance(parsed, list) else []
        except ValueError:
            valid_detail = []
        session.add(VideoScoreRun(
            run_id=run.id, video_id=row.video_id, final_score=row.final_score,
            base_final=row.base_final, personalized_final=row.personalized_final,
            eligible_count=0 if row.identity_count is None else row.identity_count,
            scored_count=sum(1 for item in valid_detail
                             if isinstance(item, dict)
                             and item.get("personalized_score") is not None),
            detail=_json(valid_detail)))
    _set_active_run(session, run.id)
    session.commit()
    return run


def materialize_run(session: Session, run_id: int,
                    expected_previous_run: int | None = None, before_publish=None, after_publish=None) -> ScoreRun:
    # SQLite 先取得写锁，再检查和发布，避免检查与写入间发生并发修改。
    session.execute(update(KVSetting).where(KVSetting.key == ACTIVE_RUN_KEY)
                    .values(value=KVSetting.value, updated_at=KVSetting.updated_at))
    session.expire_all()
    if before_publish is not None:
        before_publish()
    if active_run_id(session) != expected_previous_run:
        raise ValueError("active score run changed before activation")
    run = session.get(ScoreRun, run_id)
    if run is None or run.status != "ready":
        raise ValueError("score run is not ready for activation")
    if run.input_revision != _input_revision(session):
        raise ValueError("score run input revision is stale")

    identity_rows = session.execute(
        select(IdentityScoreRun.identity_id, IdentityScoreRun.score, IdentityScoreRun.input_revision)
        .where(IdentityScoreRun.run_id == run_id)).all()
    video_rows = session.execute(
        select(VideoScoreRun).where(VideoScoreRun.run_id == run_id)).scalars().all()
    authoritative_video_ids = set(session.execute(
        select(FaceIdentity.video_id).distinct()).scalars())
    if {row.video_id for row in video_rows} != authoritative_video_ids:
        raise ValueError("score run video set does not match current identities")
    previous_rows = session.execute(
        select(ScoreRun).where(ScoreRun.status == "active")).scalars().all()
    for previous in previous_rows:
        previous.status = "ready"
    run.status = "active"
    run.activated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    session.execute(update(FaceScore).values(
        personalized_score=None, pers_model_version=None,
        pers_run_id=None, pers_input_revision=None))
    for start in range(0, len(identity_rows), CHUNK_SIZE):
        chunk = identity_rows[start:start + CHUNK_SIZE]
        stmt = sqlite_insert(FaceScore).values([
            {"identity_id": identity_id, "personalized_score": score,
             "pers_model_version": run.model_version, "pers_run_id": run.id,
             "pers_input_revision": input_revision}
            for identity_id, score, input_revision in chunk])
        stmt = stmt.on_conflict_do_update(
            index_elements=[FaceScore.identity_id],
            set_={"personalized_score": stmt.excluded.personalized_score,
                  "pers_model_version": stmt.excluded.pers_model_version,
                  "pers_run_id": stmt.excluded.pers_run_id,
                  "pers_input_revision": stmt.excluded.pers_input_revision})
        session.execute(stmt)

    for video in video_rows:
        current = session.get(VideoScore, video.video_id)
        if current is None:
            current = VideoScore(video_id=video.video_id)
            session.add(current)
        detail = json.loads(video.detail or "[]")
        current.final_score = video.final_score
        current.base_final = video.base_final
        current.personalized_final = video.personalized_final
        current.identity_count = video.eligible_count
        current.topk_detail = video.detail
        source_model = (f"pers:{run.model_version}" if video.personalized_final is not None
                        and video.scored_count == video.eligible_count
                        else f"pending:{run.model_version}")
        current.score_model_version = f"{source_model}:run:{run.id}"
    session.execute(delete(VideoScore).where(
        VideoScore.video_id.not_in(authoritative_video_ids)))
    _set_active_pers_model(session, run.model_version)
    _set_active_run(session, run.id)
    if after_publish is not None:
        after_publish(run)
    session.commit()
    return run


def restore_run(session: Session, models_dir: Path, run_id: int, *,
                expected_previous_run: int | None) -> ScoreRun:
    """恢复曾启用的发布参考；变化及新增对象保持待评分并由增量任务补齐。"""
    try:
        session.execute(update(KVSetting).where(KVSetting.key == ACTIVE_RUN_KEY)
            .values(value=KVSetting.value, updated_at=KVSetting.updated_at))
        session.expire_all()
        if active_run_id(session) != expected_previous_run:
            raise ValueError("active score run changed before restoration")
        run = session.get(ScoreRun, run_id)
        if (run is None or run.status not in ("ready", "active") or not run.activated_at
                or not run.model_version or not run.model_hash):
            raise ValueError("only a previously published model run can be restored")
        model = personalizer._load(models_dir, run.model_version)
        if model["model_hash"] != run.model_hash:
            raise ValueError("published model hash changed")
        from app.services import aggregator, incremental_scores
        incremental_scores._reference(session, run)
        snapshots = {row.identity_id: row for row in session.execute(
            select(IdentityScoreRun).where(IdentityScoreRun.run_id == run_id)).scalars()}
        for previous in session.execute(select(ScoreRun).where(ScoreRun.status == "active")).scalars():
            previous.status = "ready"
        run.status = "active"
        _set_active_pers_model(session, run.model_version)
        _set_active_run(session, run.id)
        rows = session.execute(select(FaceIdentity, FaceScore, Face.quality_score)
            .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id)
            .outerjoin(Face, Face.id == FaceIdentity.rep_face_id)).all()
        video_ids = set()
        for identity, score, quality in rows:
            video_ids.add(identity.video_id)
            snapshot = snapshots.get(identity.id)
            if (snapshot is None or snapshot.input_revision is None
                    or snapshot.input_revision != scoring_inputs.revision(identity, score, quality)):
                continue
            if score is None:
                score = FaceScore(identity_id=identity.id)
                session.add(score)
            score.personalized_score = snapshot.score
            score.pers_model_version = run.model_version
            score.pers_run_id = run.id
            score.pers_input_revision = snapshot.input_revision
        session.flush()
        for video_id in sorted(video_ids):
            aggregator.recompute_video(session, video_id, commit=False)
        session.commit()
        return run
    except Exception:
        session.rollback()
        raise
