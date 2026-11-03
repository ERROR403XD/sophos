import json
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from app.db.models import (BlindAnnotationPair, BlindAnnotationSession, Face,
                           FaceIdentity, FaceScore, KVSetting, PairComparison,
                           UserRating, Video)
from app.services import preference_protocol as protocol


def _object(identity_id, video_id, direction):
    return {"id": identity_id, "video_id": video_id,
            "feature": np.r_[np.asarray(direction, dtype=np.float32), 0.5, 0.8]}


def test_groups_join_same_video_and_suspected_duplicate_without_identity_claim():
    vectors = np.eye(512, dtype=np.float32)
    objects = {1: _object(1, 1, vectors[0]), 2: _object(2, 1, vectors[1]),
               3: _object(3, 2, vectors[1]), 4: _object(4, 3, vectors[2])}
    groups, links = protocol.correlated_groups(objects)
    assert groups[1] == groups[2] == groups[3]
    assert groups[4] != groups[1]
    assert links == [{"left": 2, "right": 3, "cosine": 1.0}]


def test_reserved_groups_and_cross_split_pairs_never_enter_training():
    objects = {identity_id: _object(identity_id, identity_id, np.ones(512))
               for identity_id in range(1, 41)}
    groups = {identity_id: identity_id for identity_id in objects}
    groups[2] = groups[1]
    ratings = [{"id": identity_id, "identity_id": identity_id,
                "rating_type": "thumbs", "rating_value": "up"}
               for identity_id in objects]
    first = protocol.partition_manifest(objects, groups, {1}, ratings, [])
    training = first["partitions"]["training"]["identity_ids"]
    validation = first["partitions"]["validation"]["identity_ids"]
    assert training and validation
    pairs = [{"id": 1, "winner_identity_id": training[0], "loser_identity_id": validation[0]},
             {"id": 2, "winner_identity_id": training[0], "loser_identity_id": training[1]},
             {"id": 3, "winner_identity_id": 2, "loser_identity_id": training[0]}]
    result = protocol.partition_manifest(objects, groups, {1}, ratings, pairs)
    assert result["partitions"]["regression"]["identity_ids"] == [1, 2]
    assert result["partitions"]["training"]["pair_ids"] == [2]
    assert result["partitions"]["validation"]["pair_ids"] == []
    assert result["fresh_test"]["status"] == "awaiting_future_feedback"
    assert result["partitions"]["fresh_test"]["identity_ids"] == []
    assert set(result["partitions"]["training"]["thumbs_rating_ids"]) == set(training)
    assert result == protocol.partition_manifest(objects, groups, {1}, ratings[::-1], pairs)


def test_latest_rating_per_type_and_missing_features_are_explicit():
    objects = {1: _object(1, 1, np.ones(512)), 2: {"feature": None}}
    groups = {1: 1, 2: 2}
    ratings = [
        {"id": 1, "identity_id": 1, "rating_type": "thumbs", "rating_value": "down"},
        {"id": 2, "identity_id": 1, "rating_type": "score", "rating_value": "8"},
        {"id": 3, "identity_id": 1, "rating_type": "thumbs", "rating_value": "up"},
        {"id": 4, "identity_id": 2, "rating_type": "thumbs", "rating_value": "up"}]
    result = protocol.partition_manifest(objects, groups, set(), ratings, [], validation_fraction=1e-9)
    training = result["partitions"]["training"]
    assert training["thumbs_rating_ids"] == [3]
    assert training["score_rating_ids"] == [2]
    assert result["excluded"]["rating_missing_feature"] == 1


def test_paired_bootstrap_retains_correlated_pairs_and_refuses_false_precision():
    rows = [{"left": 1, "right": 2, "personal_correct": 1, "base_correct": 0},
            {"left": 2, "right": 3, "personal_correct": 0, "base_correct": 1}]
    result = protocol.paired_comparison(rows, {1: 1, 2: 2, 3: 3})
    assert result["delta"] == 0
    assert result["clusters"] == 1
    assert result["largest_cluster"] == 2
    assert result["ci"] is None
    assert result["reason"] == "fewer_than_8_independent_components"


def test_paired_bootstrap_is_reproducible_and_excludes_unmatched_predictions():
    rows = [{"left": index * 2, "right": index * 2 + 1,
             "personal_correct": int(index % 3 != 0), "base_correct": 0}
            for index in range(12)]
    rows.append({"left": 0, "right": 1, "personal_correct": None, "base_correct": 1})
    groups = {identity_id: identity_id for identity_id in range(24)}
    result = protocol.paired_comparison(rows, groups, draws=200)
    assert result == protocol.paired_comparison(rows, groups, draws=200)
    assert result["pairs"] == 12
    assert result["delta"] == pytest.approx(2 / 3)
    assert result["ci"][0] <= result["delta"] <= result["ci"][1]


def test_dominant_component_cannot_produce_a_misleading_confidence_interval():
    rows = [{"left": index * 2, "right": index * 2 + 1,
             "personal_correct": 1, "base_correct": 0} for index in range(8)]
    rows.extend([rows[0]] * 100)
    result = protocol.paired_comparison(rows, {identity_id: identity_id for identity_id in range(16)})
    assert result["clusters"] == 8
    assert result["effective_clusters"] < 2
    assert result["ci"] is None
    assert result["reason"] == "insufficient_effective_components_due_to_cluster_imbalance"


def _seed(db):
    identities = []
    for index in range(3):
        video = Video(path=f"/synthetic/{index}.mp4", filename=f"{index}.mp4", dir_path="/synthetic")
        db.add(video)
        db.flush()
        face = Face(video_id=video.id, quality_score=0.8)
        db.add(face)
        db.flush()
        identity = FaceIdentity(video_id=video.id, rep_face_id=face.id, n_samples=1,
                                mean_embedding=np.eye(512, dtype=np.float32)[index].tobytes())
        db.add(identity)
        db.flush()
        db.add(FaceScore(identity_id=identity.id, base_score=20.0 + index * 30,
                         base_model_version="synthetic"))
        identities.append(identity)
    session = BlindAnnotationSession(strategy="synthetic", requested_pairs=2, manifest="{}")
    db.add(session)
    db.flush()
    for offset, answer in enumerate(("prefer_left", "tie")):
        left, right = identities[offset].id, identities[offset + 1].id
        db.add(BlindAnnotationPair(session_id=session.id, left_identity_id=left,
                                  right_identity_id=right, low_identity_id=left,
                                  high_identity_id=right, status="answered", answer=answer))
    db.add(KVSetting(key="training_dataset_id", value=json.dumps("synthetic-dataset")))
    db.add(UserRating(identity_id=identities[2].id, rating_type="thumbs", rating_value="up"))
    db.add(PairComparison(winner_identity_id=identities[0].id, loser_identity_id=identities[2].id))
    db.commit()
    weights = np.zeros(514, dtype=np.float32)
    weights[0] = 1
    model = {"w": weights, "b": 0, "x_mean": np.zeros(514), "x_std": np.ones(514),
             "model_hash": "a" * 64, "training_manifest": {
                 "dataset_id": "synthetic-dataset", "identity_ids": [], "rating_ids": [], "pair_ids": []}}
    return identities, model


def _read_only(db):
    connection = sqlite3.connect(Path(db.bind.url.database).as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def test_audit_readonly_reproduces_baselines_and_detects_feature_revision(db):
    identities, model = _seed(db)
    connection = _read_only(db)
    try:
        report = protocol.audit_snapshot(connection, model)
        assert report == protocol.audit_snapshot(connection, model)
        assert connection.total_changes == 0
        assert report["metrics"]["personal"]["correct"] == 1
        assert report["metrics"]["base"]["correct"] == 0
        assert report["excluded_blind_answers"] == {"tie": 1}
        assert report["isolation"]["dataset_matches"]
        assert report["isolation"]["similarity_is_identity_truth"] is False
        assert report["isolation"]["regression_is_fresh_test"] is False
        assert report["predictions"][0]["left_revision"]
    finally:
        connection.close()
    db.get(Face, identities[0].rep_face_id).quality_score = 0.4
    db.commit()
    connection = _read_only(db)
    try:
        changed = protocol.audit_snapshot(connection, model)
        assert changed["input_revision"] != report["input_revision"]
        assert changed["predictions"][0]["left_revision"] != report["predictions"][0]["left_revision"]
    finally:
        connection.close()


def test_missing_base_and_malformed_embedding_do_not_become_successes(db):
    identities, model = _seed(db)
    identities[0].mean_embedding = b"invalid"
    db.query(FaceScore).filter_by(identity_id=identities[1].id).one().base_score = None
    db.commit()
    connection = _read_only(db)
    try:
        report = protocol.audit_snapshot(connection, model)
        assert report["metrics"]["personal"]["missing"] == 1
        assert report["metrics"]["base"]["missing"] == 1
        assert report["comparison"]["overall"]["pairs"] == 0
        assert report["predictions"][0]["stratum"] == "missing_base"
    finally:
        connection.close()


def test_training_overlap_and_dataset_mismatch_are_reported(db):
    identities, model = _seed(db)
    model["training_manifest"] = {"identity_ids": [identities[0].id], "dataset_id": "other"}
    connection = _read_only(db)
    try:
        report = protocol.audit_snapshot(connection, model)
        assert report["isolation"]["identity_overlap"] == [identities[0].id]
        assert report["isolation"]["video_overlap"] == [identities[0].video_id]
        assert report["isolation"]["dataset_matches"] is False
    finally:
        connection.close()


def test_exact_ten_point_gap_is_not_misclassified_by_normalization_roundoff(db):
    identities, model = _seed(db)
    db.query(FaceScore).filter_by(identity_id=identities[1].id).one().base_score = 30.0
    db.commit()
    connection = _read_only(db)
    try:
        report = protocol.audit_snapshot(connection, model)
        assert report["predictions"][0]["base_margin"] == -10.0
        assert report["predictions"][0]["stratum"] == "far"
        assert report["comparison"]["near"]["pairs"] == 0
    finally:
        connection.close()
