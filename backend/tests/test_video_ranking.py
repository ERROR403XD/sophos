"""S5 人物去重、候选数校正、冻结发布与排行榜一致性。"""
import itertools
import json
import math
from pathlib import Path

import numpy as np
import pytest

from app.api import videos
from app.config import settings
from app.db.models import Face, FaceScore, VideoScore
from app.services import aggregator, analyzer, score_runs
from app.services.video_ranking import Candidate, Policy, person_groups, top_mean
from tests.test_aggregator import _mk_identity, _mk_video
from tests.test_incremental_scores import write_model


POLICY = Policy(3, 6, 0.75, 0.5)


def candidate(key, angle, *times, quality=0.8):
    vector = np.zeros(512, dtype=np.float32)
    vector[:2] = (math.cos(math.radians(angle)), math.sin(math.radians(angle)))
    return Candidate(key, len(times), quality, vector.tobytes(), times)


def test_complete_link_is_order_invariant_and_avoids_similarity_chains():
    rows = [candidate(1, 0, 1), candidate(2, 30, 2), candidate(3, 60, 3)]
    for order in itertools.permutations(rows):
        assert person_groups(list(order), POLICY) == [[1, 2], [3]]


def test_any_cooccurrence_vetoes_join_including_nonrepresentatives():
    first = candidate(1, 0, 0, 10)
    second = candidate(2, 0, 2, 12)
    third = candidate(3, 0, 12.5)
    assert person_groups([first, second, third], POLICY) == [[1, 2], [3]]
    assert person_groups([first, candidate(4, 0, 10.5)], POLICY) == [[1], [4]]


@pytest.mark.parametrize("embedding", [None, b"broken", bytes(2048),
                                       np.full(512, np.nan, np.float32).tobytes()])
def test_incomplete_evidence_keeps_separate_candidates(embedding):
    first = candidate(1, 0, 0)
    bad = Candidate(2, 1, 0.8, embedding, (2,))
    incomplete = Candidate(3, 2, 0.8, first.embedding, (5,))
    unknown = Candidate(4, 1, 0.8, first.embedding, (None,))
    assert person_groups([first, bad, incomplete, unknown], POLICY) == [[3], [1], [2], [4]]


def test_candidate_budget_excludes_weak_extremes_and_cannot_hide_missing_personal_scores(db):
    video = _mk_video(db, "budget.mp4")
    identities = [_mk_identity(db, video, score, n_samples=1, rep_quality=0.9)
                  for score in (50, 40, 30, 60, 70, 80)]
    extra = _mk_identity(db, video, 100, n_samples=1, rep_quality=0.36)
    rows = aggregator.eligible_by_video(db, [video.id])[video.id]
    personal = {identity.id: 100 - i * 10 - 1 for i, identity in enumerate(identities)}
    summary = aggregator.summarize(rows, personal, POLICY)
    assert summary["eligible"] == 7 and summary["candidate_count"] == 6
    assert summary["base"] == 70 and summary["personalized"] is None
    personal[extra.id] = 99.99
    summary = aggregator.summarize(rows, personal, POLICY)
    assert summary["personalized"] == 89
    assert [item["identity_id"] for item in summary["detail"]] == [i.id for i in identities[:3]]
    assert aggregator.summarize(rows, personal, None)["base"] == 83.33


def test_adding_fragment_preserves_score_and_listing_order(db):
    video = _mk_video(db, "fragments.mp4")
    other = _mk_video(db, "other.mp4")
    _mk_identity(db, other, 72, n_samples=1)
    aggregator.recompute_video(db, other.id)
    first = _mk_identity(db, video, 90, n_samples=1)
    _mk_identity(db, video, 50, n_samples=1)
    fragment = _mk_identity(db, video, 99, n_samples=1, rep_quality=0.5)
    db.get(Face, fragment.rep_face_id).timestamp_sec = 10
    result = aggregator.recompute_video(db, video.id)
    assert result["person_count"] == 2 and result["final"] == 70
    detail = json.loads(db.get(VideoScore, video.id).topk_detail)
    assert detail[0]["group_identity_ids"] == [first.id, fragment.id]
    page = videos.list_videos(db=db, page_size=1)
    assert page["items"][0]["id"] == other.id
    assert videos.list_videos(db=db, page=2, page_size=1)["items"][0]["score_person_count"] == 2
    db.get(Face, fragment.rep_face_id).timestamp_sec = 0
    db.commit()
    assert videos.get_video(video.id, db=db)["final_score"] is None
    assert aggregator.recompute_video(db, video.id)["final"] == 79.67
    assert videos.list_videos(db=db, page_size=1)["items"][0]["id"] == video.id


def test_frozen_policy_applies_to_listing_and_rolling_updates(db, tmp_path, monkeypatch):
    video = _mk_video(db, "frozen.mp4")
    first = _mk_identity(db, video, 40, n_samples=1)
    second = _mk_identity(db, video, 90, n_samples=1)
    db.get(Face, second.rep_face_id).timestamp_sec = 3
    db.commit()
    write_model(tmp_path)
    run = score_runs.build_score_run(db, tmp_path, "v1")
    score_runs.materialize_run(db, run.id)
    assert aggregator.parse_policy(run.aggregation_version) == Policy.current()
    monkeypatch.setattr(settings, "merge_cooccur_tolerance_sec", 5)
    assert aggregator.recompute_video(db, video.id)["base"] == 40
    assert videos.get_video(video.id, db=db)["score_person_count"] == 1
    score = db.query(FaceScore).filter_by(identity_id=first.id).one()
    score.pers_input_revision = "expired"
    db.commit()
    assert videos.get_video(video.id, db=db)["final_score"] is None


@pytest.mark.parametrize("change", ["timestamp", "budget", "cosine"])
def test_publish_rejects_stale_aggregation_inputs(db, tmp_path, monkeypatch, change):
    video = _mk_video(db, "changed.mp4")
    identity = _mk_identity(db, video, 70, n_samples=2)
    frame = Face(video_id=video.id, identity_id=identity.id, timestamp_sec=20)
    db.add(frame)
    db.commit()
    write_model(tmp_path)
    run = score_runs.build_score_run(db, tmp_path, "v1")
    if change == "timestamp":
        frame.timestamp_sec = 30
        db.commit()
    elif change == "budget":
        monkeypatch.setattr(settings, "video_candidate_budget", 12)
    else:
        monkeypatch.setattr(settings, "video_dedup_cosine", 0.9)
    with pytest.raises(ValueError, match="stale"):
        score_runs.materialize_run(db, run.id)
    db.rollback()
    assert score_runs.active_run_id(db) is None


def test_expected_budget_matches_exhaustive_sampling(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    from evaluate_video_ranking import budget_weights

    values = [99, 80, 75, 60, 53, 49, 35, 10]
    exact = np.mean([np.mean(group[:3]) for group in itertools.combinations(values, 6)])
    weights = budget_weights(len(values), 6, 3)
    assert sum(weights) == pytest.approx(1)
    assert np.dot(weights, values) == pytest.approx(exact)


def test_external_video_uses_same_groups_and_eligible_scores():
    rows = [candidate(1, 0, 0), candidate(2, 0, 5), candidate(3, 90, 6)]
    faces = [{"index": row.identity_id, "n_samples": 1, "score": score, "quality": 0.8}
             for row, score in zip(rows, [60, 80, 40])]
    assert analyzer._video_summary(faces, [row.embedding for row in rows], [row.times for row in rows]) == 50
    assert top_mean([], {}, POLICY) == (None, [])


def test_score_and_budget_boundaries(monkeypatch):
    monkeypatch.setattr(settings, "topk", 4)
    monkeypatch.setattr(settings, "video_candidate_budget", 1)
    assert Policy.current().budget == 4
    assert top_mean([[1]], {1: 0.0}, POLICY) == (0.0, [1])
    for limit in (math.inf, math.nan, -1, 0, 1.1):
        with pytest.raises(ValueError):
            Policy(3, 6, limit, 0.5)


def test_score_ties_and_low_quality_additions_are_stable(db):
    video = _mk_video(db, "stable.mp4")
    identities = [_mk_identity(db, video, 85, n_samples=1) for _ in range(8)]
    before = aggregator.recompute_video(db, video.id)
    _mk_identity(db, video, 100, n_samples=1, rep_quality=0.34)
    assert aggregator.recompute_video(db, video.id) == before
    detail = json.loads(db.get(VideoScore, video.id).topk_detail)
    assert [row["identity_id"] for row in detail] == [row.id for row in identities[:3]]
