"""聚合器测试（M4）：top-K 均值、路人过滤、无分场景、分数行滚动更新。"""
import json

import numpy as np

from app.db.models import (Face, FaceIdentity, FaceScore, KVSetting, ScoreRun, Video,
                           VideoScore)
from app.services import aggregator, scoring_inputs


def _mk_video(db, path):
    v = Video(path=path, filename=Path(path).name, dir_path=".", status="done")
    db.add(v)
    db.commit()
    db.refresh(v)
    return v


def _mk_identity(db, video, base=None, n_samples=2, rep_quality=0.8):
    f = Face(video_id=video.id, quality_score=rep_quality, timestamp_sec=0.0)
    db.add(f)
    db.flush()
    ident = FaceIdentity(video_id=video.id, rep_face_id=f.id, n_samples=n_samples,
                         mean_embedding=np.ones(512, dtype=np.float32).tobytes())
    db.add(ident)
    db.flush()
    f.identity_id = ident.id
    if base is not None:
        db.add(FaceScore(identity_id=ident.id, base_score=base, base_model_version="t"))
    db.commit()
    return ident


from pathlib import Path  # noqa: E402


def test_topk_mean_and_bystander_filter(db):
    from app.config import settings

    monkeypatch_topk = 3
    v = _mk_video(db, "X:/v/a.mp4")
    _mk_identity(db, v, base=90, n_samples=1, rep_quality=0.1)  # 路人：样本少且质量差
    _mk_identity(db, v, base=80, n_samples=3, rep_quality=0.8)
    _mk_identity(db, v, base=70, n_samples=1, rep_quality=0.5)  # 样本少但质量达标
    _mk_identity(db, v, base=60, n_samples=2)
    _mk_identity(db, v, base=50, n_samples=2)

    original_topk = settings.topk
    settings.topk = monkeypatch_topk
    try:
        info = aggregator.recompute_video(db, v.id)
    finally:
        settings.topk = original_topk
    assert info["eligible"] == 4
    assert info["base"] == round((80 + 70 + 60) / 3, 2)

    row = db.get(VideoScore, v.id)
    assert row.final_score == info["base"]
    assert row.identity_count == 4
    assert len(json.loads(row.topk_detail)) == 3
    assert "base:t" in (row.score_model_version or "")


def test_no_scores_video(db):
    v = _mk_video(db, "X:/v/b.mp4")
    _mk_identity(db, v, base=None)
    info = aggregator.recompute_video(db, v.id)
    assert info["base"] is None and info["final"] is None
    row = db.get(VideoScore, v.id)
    assert row is not None and row.identity_count == 0 and row.final_score is None


def test_recompute_overwrites(db):
    v = _mk_video(db, "X:/v/c.mp4")
    ident = _mk_identity(db, v, base=40, n_samples=2)
    aggregator.recompute_video(db, v.id)
    row = db.get(VideoScore, v.id)
    assert row.final_score == 40.0
    # 分数变化后重算 → 覆盖（滚动更新语义）
    fs = db.query(FaceScore).filter_by(identity_id=ident.id).first()
    fs.base_score = 90.0
    db.commit()
    info = aggregator.recompute_video(db, v.id)
    assert info["base"] == 90.0


def test_active_personalized_scores_select_topk_and_stale_scores_are_ignored(db):
    from app.config import settings

    original_topk = settings.topk
    settings.topk = 3
    v = _mk_video(db, "X:/v/personalized.mp4")
    identities = [
        _mk_identity(db, v, base=50, n_samples=2),
        _mk_identity(db, v, base=90, n_samples=2),
        _mk_identity(db, v, base=80, n_samples=2),
        _mk_identity(db, v, base=70, n_samples=2),
    ]
    personalized = {identities[0].id: 70.0,
                    identities[1].id: 60.0,
                    identities[2].id: 65.0,
                    identities[3].id: 80.0}
    for identity in identities:
        score = db.get(FaceScore, identity.id)
        score.personalized_score = personalized[identity.id]
        score.pers_model_version = "v1"
        score.pers_run_id = 1
        score.pers_input_revision = scoring_inputs.revision(identity, score, 0.8)
    db.add(ScoreRun(id=1, status="active", model_version="v1", input_revision="test",
                    aggregation_version="test", ranking_version="test",
                    expected_identities=len(identities), expected_videos=1))
    db.add(KVSetting(key="active_pers_model", value='"v1"'))
    db.add(KVSetting(key="active_score_run_id", value='1'))
    db.commit()

    try:
        info = aggregator.recompute_video(db, v.id)
        row = db.get(VideoScore, v.id)
        top_ids = [item["identity_id"] for item in json.loads(row.topk_detail)]
        assert top_ids == [identities[3].id, identities[0].id, identities[2].id]
        assert info["personalized"] == round((80 + 70 + 65) / 3, 2)
        assert row.final_score == row.personalized_final

        db.get(KVSetting, "active_pers_model").value = '"v2"'
        db.commit()
        info = aggregator.recompute_video(db, v.id)
        row = db.get(VideoScore, v.id)
        top_ids = [item["identity_id"] for item in json.loads(row.topk_detail)]
        assert top_ids == [identities[1].id, identities[2].id, identities[3].id]
        assert info["personalized"] is None
        assert row.final_score is None
    finally:
        settings.topk = original_topk


def test_personalized_topk_is_independent_and_requires_full_coverage(db):
    from app.config import settings

    original_topk = settings.topk
    settings.topk = 2
    v = _mk_video(db, "X:/v/score-contract.mp4")
    identities = [
        _mk_identity(db, v, base=10, n_samples=2),
        _mk_identity(db, v, base=90, n_samples=2),
        _mk_identity(db, v, base=80, n_samples=2),
    ]
    personalized = {identities[0].id: 90.0,
                    identities[1].id: 50.0,
                    identities[2].id: 70.0}
    for identity in identities:
        score = db.get(FaceScore, identity.id)
        score.personalized_score = personalized[identity.id]
        score.pers_model_version = "v1"
        score.pers_run_id = 1
        score.pers_input_revision = scoring_inputs.revision(identity, score, 0.8)
    db.add(ScoreRun(id=1, status="active", model_version="v1", input_revision="test",
                    aggregation_version="test", ranking_version="test",
                    expected_identities=len(identities), expected_videos=1))
    db.add(KVSetting(key="active_pers_model", value='"v1"'))
    db.add(KVSetting(key="active_score_run_id", value='1'))
    db.commit()

    try:
        info = aggregator.recompute_video(db, v.id)
        row = db.get(VideoScore, v.id)
        top_ids = [item["identity_id"] for item in json.loads(row.topk_detail)]
        assert top_ids == [identities[0].id, identities[2].id]
        assert info["eligible"] == 3
        assert info["scored"] == 3
        assert row.score_model_version == "pers:v1:run:1"

        db.get(FaceScore, identities[0].id).personalized_score = None
        db.commit()
        info = aggregator.recompute_video(db, v.id)
        row = db.get(VideoScore, v.id)
        top_ids = [item["identity_id"] for item in json.loads(row.topk_detail)]
        assert top_ids == [identities[1].id, identities[2].id]
        assert info["eligible"] == 3
        assert info["scored"] == 2
        assert info["personalized"] is None
        assert row.final_score is None
        assert row.score_model_version == "pending:v1:run:1"
    finally:
        settings.topk = original_topk


def test_invalid_base_quality_and_stale_detail_are_excluded(db):
    video = _mk_video(db, "X:/v/invalid.mp4")
    _mk_identity(db, video, base=float("inf"))
    _mk_identity(db, video, base=-1)
    _mk_identity(db, video, base=101)
    _mk_identity(db, video, base=99, rep_quality=float("inf"))
    _mk_identity(db, video, base=99, rep_quality=-0.1)
    identity = _mk_identity(db, video, base=0)
    score = db.query(FaceScore).filter_by(identity_id=identity.id).one()
    score.personalized_score = float("inf")
    db.commit()
    result = aggregator.recompute_video(db, video.id)
    assert result["eligible"] == 1 and result["final"] == 0
    detail = json.loads(db.get(VideoScore, video.id).topk_detail)
    assert detail[0]["personalized_score"] is None
