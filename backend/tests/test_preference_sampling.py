"""日常抽样、新鲜评估与训练边界的联合回归。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import numpy as np
import pytest
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (FaceIdentity, PreferenceExposure, PreferenceGroup,
                           PreferenceTestUse, PreferenceUpdate, Video)
from app.services import (pairs, personalizer, preference_dataset, preference_feedback as feedback,
                          preference_partitions as partitions, preference_release as release,
                          preference_updates as updates)
from tests.test_preference_feedback import group_for, identity


def new_groups(db, role, start, count):
    records = [identity(db, position) for position in range(start, start + count)]
    for record in records:
        group_for(db, record, role)
    return records


def test_quota_and_isolation_through_real_feedback(db, tmp_path, monkeypatch):
    partitions.initialize(db)
    db.commit()
    monkeypatch.setattr(settings, "preference_fresh_pair_interval", 4)
    new_groups(db, "fresh_test", 0, 4)
    new_groups(db, "training", 4, 12)
    shown = []
    for index in range(8):
        item = feedback.create(db, mode="pair")
        assert item.role == ("fresh_test" if index % 4 == 0 else "training")
        shown.extend((item.left_group_id, item.right_group_id))
        feedback.answer(db, item.id, "prefer_left")
        db.commit()
    assert len(set(shown)) == 16
    data = preference_dataset.build(db, tmp_path)["partitions"]
    train, test = data["training"], data["fresh_test"]
    assert len(train["pairs"]) == 6 and len(test["pairs"]) == 2
    for field in ("group_ids", "identity_ids"):
        assert set(train[field]).isdisjoint(test[field])
    assert set(personalizer._training_identity_ids(db)) == set(train["identity_ids"])
    assert set(pairs._isolated_identity_rows(db, 50)) == set(train["identity_ids"])


def test_quota_can_find_unassigned_fresh_videos_beyond_large_history(db, monkeypatch):
    old = identity(db)
    db.add_all(FaceIdentity(video_id=old.video_id, n_samples=1) for _ in range(350))
    db.commit()
    partitions.initialize(db)
    db.commit()
    monkeypatch.setattr(partitions, "_role", lambda seed, video, future:
                        "fresh_test" if future else "training")
    new = [identity(db, i) for i in (1, 2)]
    item = feedback.create(db, mode="pair")
    assert item.role == "fresh_test"
    assert {item.left_identity_id, item.right_identity_id} == {record.id for record in new}


def test_only_one_fresh_root_falls_back_to_ordinary_pair(db):
    partitions.initialize(db)
    db.commit()
    first = new_groups(db, "fresh_test", 0, 1)[0]
    identity(db, 1, video=db.get(Video, first.video_id))
    new_groups(db, "training", 2, 2)
    item = feedback.create(db, mode="pair")
    assert item.role == "training"
    db.commit()
    with pytest.raises(LookupError):
        feedback.create(db, mode="pair")


def test_exposure_rotation_counts_pending_skip_and_undo(db):
    partitions.initialize(db)
    db.commit()
    for index, record in enumerate(new_groups(db, "training", 0, 8)):
        identity(db, 20 + index, video=db.get(Video, record.video_id))
    seen = []
    for index in range(8):
        item = feedback.create(db)
        seen.append(item.left_group_id)
        if index % 2:
            feedback.answer(db, item.id, "skip")
            feedback.undo(db, item.id)
        db.commit()
    assert len(set(seen)) == 8
    assert feedback.create(db).left_group_id in seen


def test_late_neighbor_requeues_at_actual_exposure_count(db, monkeypatch):
    partitions.initialize(db)
    db.commit()
    monkeypatch.setattr(partitions, "_role", lambda *_: "training")
    monkeypatch.setattr(feedback.random.SystemRandom, "shuffle", lambda self, values: values.sort())
    first = new_groups(db, "training", 0, 1)[0]
    assert feedback.create(db).left_identity_id == first.id
    db.commit()
    # 负的视频键先出队，归组后才得知它属于已展示的训练组。
    neighbor = identity(db, 0)
    unseen = new_groups(db, "training", 1, 2)
    pair = feedback.create(db, mode="pair")
    assert {pair.left_identity_id, pair.right_identity_id} == {item.id for item in unseen}
    db.commit()
    assert feedback.create(db).left_identity_id == neighbor.id


def test_automatic_sampling_excludes_consumed_alias_and_regression(db):
    partitions.initialize(db)
    db.commit()
    fresh = new_groups(db, "fresh_test", 0, 1)[0]
    root = partitions.assign(db, fresh.id)
    alias = PreferenceGroup(role="fresh_test", origin="prospective", parent_id=root.id)
    update = PreferenceUpdate(status="keep_current")
    db.add_all([alias, update])
    db.flush()
    db.add(PreferenceTestUse(group_id=alias.id, update_id=update.id, candidate_hash="test"))
    db.commit()
    new_groups(db, "regression", 1, 1)
    with pytest.raises(LookupError):
        feedback.create(db)
    assert updates._consumed_roots(db) == {root.id: {update.id}}


def test_concurrent_creates_do_not_reuse_groups(db):
    partitions.initialize(db)
    db.commit()
    new_groups(db, "training", 0, 4)
    barrier = Barrier(2)
    engine = db.get_bind()

    def pick():
        with Session(engine, autoflush=False) as other:
            barrier.wait(timeout=10)
            item = feedback.create(other, mode="pair")
            groups = {item.left_group_id, item.right_group_id}
            other.commit()
            return groups

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(lambda _: pick(), range(2)))
    assert first.isdisjoint(second)
    assert db.query(PreferenceExposure).count() == 2


def test_isolated_picker_checks_unassigned_neighbors(db):
    partitions.initialize(db)
    db.commit()
    new_groups(db, "fresh_test", 0, 1)
    identity(db, 0)
    new_groups(db, "training", 1, 1)
    assert pairs.pick_pair(db, strategy="isolated_training") is None


def test_stale_exposure_cannot_be_relabelled_as_fresh(db, tmp_path):
    partitions.initialize(db)
    db.commit()
    new_groups(db, "fresh_test", 0, 2)
    item = feedback.create(db, mode="pair")
    feedback.answer(db, item.id, "prefer_right")
    item.left_group_id = item.right_group_id
    db.commit()
    data = preference_dataset.build(db, tmp_path)
    assert data["excluded"]["exposure_group_changed"] == 1
    assert not data["partitions"]["fresh_test"]["identity_ids"]


def fresh_pool(size, near_from):
    identifiers = list(range(2 * size))
    labels = [{"event_id": i + 1, "pair_id": i + 1, "identity_ids": [2 * i, 2 * i + 1],
               "target": 1.0} for i in range(size)]
    return {"identity_ids": identifiers, "group_ids": [i + 1 for i in identifiers],
            "base_scores": [v for i in range(size) for v in (50, 55 if i >= near_from else 70)],
            "features": np.zeros((2 * size, 514)),
            "manifest": {"generation": {"seed": "test-seed"}, "role": "fresh_test",
                         "input_revisions": {str(i): str(i) for i in identifiers},
                         "labels": {"pairs": labels}}}


def test_full_pool_unlocks_stratum_after_first_300_and_is_replayable(db):
    fresh = fresh_pool(600, 550)
    batch = updates._cohort(db, fresh)
    result = release.eligibility(batch)
    assert result["eligible"]
    assert result["structure"]["near"]["pairs"] >= release.MIN_STRATUM_PAIRS
    assert len(batch["pairs"]) == 300
    assert len(set(batch["group_ids"])) == 600
    assert db.query(PreferenceTestUse).count() == 0
    picked = [label["event_id"] for label in batch["manifest"]["labels"]["pairs"]]
    assert any(event_id > 550 for event_id in picked)
    labels = fresh["manifest"]["labels"]["pairs"]
    labels.reverse()
    for label in labels:
        label["identity_ids"].reverse()
    replay, _ = release.select_cohort(fresh, set())
    assert [label["event_id"] for label in replay] == picked
    remaining, _ = release.select_cohort(fresh, set(batch["group_ids"]))
    assert len(remaining) == 300
    assert set(picked).isdisjoint(row["event_id"] for row in remaining)


def test_repeated_groups_cannot_fill_independent_quota(db):
    fresh = fresh_pool(500, 400)
    fresh["group_ids"][:600:2] = [1] * 300
    fresh["group_ids"][1] = 1
    batch = updates._cohort(db, fresh)
    assert release.eligibility(batch)["eligible"]
    assert len(batch["pairs"]) == 201
    assert len(set(batch["group_ids"])) == 402
    assert batch["manifest"]["selection"]["same_group_pairs"] == 1


def test_missing_base_beyond_cap_blocks_selection(db):
    fresh = fresh_pool(500, 250)
    fresh["base_scores"][-1] = None
    batch = updates._cohort(db, fresh)
    assert batch["manifest"]["selection"]["missing_base_pairs"] == 1
    assert not len(batch["pairs"])


def test_legacy_picker_rotates_ids_outside_fixed_prefix(db):
    db.add_all(FaceIdentity(video_id=0, n_samples=1) for _ in range(80))
    db.commit()
    # 控制 SQLite 的随机键，确保两个窗口完全不相交。
    driver = db.connection().connection.driver_connection
    ascending = iter(range(80))
    driver.create_function("random", 0, lambda: next(ascending))
    first = pairs._isolated_identity_rows(db, 20)
    descending = iter(range(80, 0, -1))
    driver.create_function("random", 0, lambda: next(descending))
    second = pairs._isolated_identity_rows(db, 20)
    assert len(first) == len(second) == 20
    assert set(first).isdisjoint(second)


def test_fresh_and_training_merge_quarantines_both_before_selection(db, tmp_path):
    partitions.initialize(db)
    db.commit()
    fresh = new_groups(db, "fresh_test", 0, 2)
    item = feedback.create(db, mode="pair")
    feedback.answer(db, item.id, "prefer_right")
    db.commit()
    training = new_groups(db, "training", 2, 2)
    other = feedback.create(db, mode="pair")
    feedback.answer(db, other.id, "prefer_left")
    db.commit()
    training[0].mean_embedding = fresh[0].mean_embedding
    db.commit()
    data = preference_dataset.build(db, tmp_path)
    assert data["excluded"]["quarantined"] == 2
    assert not data["partitions"]["training"]["identity_ids"]
    assert not data["partitions"]["fresh_test"]["identity_ids"]
    assert partitions.assign(db, training[0].id).quarantined
