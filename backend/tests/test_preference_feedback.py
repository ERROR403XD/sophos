import hashlib
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import numpy as np
import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import (BlindAnnotationPair, BlindAnnotationSession, FaceIdentity, FaceScore,
                           FeedbackEvent, PairComparison, PreferenceExposure,
                           PreferenceGroup, PreferenceObservation,
                           StimulusRevision, UserRating, Video)
from app.services import (blind_annotations, feedback_events, feedback_protection,
                          pairs, personalizer, preference_dataset, preference_evaluations,
                          preference_feedback as feedback,
                          preference_partitions as partitions)


def identity(db, position=0, *, video=None, embedding=None):
    if video is None:
        filename = f"{uuid.uuid4()}.mp4"
        video = Video(path=f"/synthetic/{filename}", filename=filename,
                      dir_path="/synthetic", status="done")
        db.add(video)
        db.flush()
    if embedding is None:
        embedding = np.zeros(512, dtype=np.float32)
        embedding[position] = 1
        embedding = embedding.tobytes()
    record = FaceIdentity(video_id=video.id, n_samples=1, mean_embedding=embedding)
    db.add(record)
    db.flush()
    db.add(FaceScore(identity_id=record.id, base_score=75, personalized_score=91))
    path = Path(settings.data_dir) / "thumbs" / f"{record.id // 1000:03d}" / f"{record.id}.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f"synthetic thumbnail {record.id}".encode())
    db.commit()
    return record


def group_for(db, record, role="training"):
    group = partitions.assign(db, record.id)
    group.role = role
    db.commit()
    return group


def exposure(db, *, mode="single", source="random"):
    records = [identity(db, position) for position in range(4)]
    partitions.initialize(db)
    for record in records:
        group_for(db, record)
    created = feedback.create(db, mode=mode, source=source)
    db.commit()
    return created


def reserve(db, left, right):
    batch = BlindAnnotationSession(strategy="random", requested_pairs=1, manifest="{}")
    db.add(batch)
    db.flush()
    db.add(BlindAnnotationPair(session_id=batch.id, left_identity_id=left.id,
        right_identity_id=right.id, low_identity_id=min(left.id, right.id),
        high_identity_id=max(left.id, right.id)))
    db.commit()


def test_historical_bootstrap_groups_video_and_neighbors_without_fresh_labels(db):
    first = identity(db, 0)
    same_video = identity(db, 1, video=db.get(Video, first.video_id))
    neighbor = identity(db, 0)
    unrelated = identity(db, 2)
    db.add(UserRating(identity_id=first.id, rating_type="score", rating_value="8"))
    db.add(UserRating(identity_id=unrelated.id, rating_type="thumbs", rating_value="up"))
    reserve(db, same_video, neighbor)
    generation = partitions.initialize(db)
    bindings = [partitions.assign(db, record.id) for record in (first, same_video, neighbor)]
    assert len({group.id for group in bindings}) == 1
    assert bindings[0].role == "regression"
    assert partitions.assign(db, unrelated.id).role in ("training", "validation")
    assert not list(db.scalars(select(PreferenceGroup).where(PreferenceGroup.role == "fresh_test")))
    assert partitions.initialize(db) == generation
    assert db.query(UserRating).count() == 2
    assert db.query(BlindAnnotationPair).count() == 1


def test_prospective_role_requires_new_video_and_time(db, monkeypatch):
    existing = identity(db, 0)
    generation = partitions.initialize(db)
    db.commit()
    monkeypatch.setattr(partitions, "_role", lambda seed, video_id, prospective: "fresh_test" if prospective else "training")
    assert partitions.assign(db, existing.id).role == "training"
    db.commit()
    future = identity(db, 1)
    assert db.get(Video, future.video_id).created_at > generation["created_at"]
    assert partitions.assign(db, future.id).role == "fresh_test"
    db.commit()
    old_time = identity(db, 2)
    db.get(Video, old_time.video_id).created_at = "2020-01-01T00:00:00+00:00"
    db.commit()
    assert partitions.assign(db, old_time.id).role == "training"


def test_old_untracked_neighbor_cannot_inherit_fresh_test(db, monkeypatch):
    historical = identity(db, 0)
    partitions.initialize(db)
    db.commit()
    monkeypatch.setattr(partitions, "_role", lambda *arguments: "fresh_test")
    future = identity(db, 0)
    fresh = partitions.assign(db, future.id)
    assert not fresh.quarantined
    db.commit()
    discovered = partitions.assign(db, historical.id)
    assert discovered.id == fresh.id
    assert discovered.quarantined and discovered.reason == "historical_neighbor"


def test_embedding_changes_keep_history_and_quarantine_cross_partition_merges(db):
    first, second = identity(db, 0), identity(db, 1)
    training = group_for(db, first)
    validation = group_for(db, second, "validation")
    original_embedding = first.mean_embedding
    first.mean_embedding = second.mean_embedding
    db.commit()
    merged = partitions.assign(db, first.id)
    assert merged.quarantined
    assert partitions.root_group(db, validation.id).id == training.id
    assert db.query(PreferenceObservation).filter_by(identity_id=first.id).count() == 2
    db.commit()
    later = identity(db, 2, embedding=original_embedding)
    assert partitions.assign(db, later.id).id == merged.id
    assert partitions.assign(db, later.id).quarantined
    assert partitions.excluded_video_ids(db) == {first.video_id, second.video_id, later.video_id}


@pytest.mark.parametrize("embedding", [b"short", np.zeros(512, dtype=np.float32).tobytes(),
                                      np.full(512, np.nan, dtype=np.float32).tobytes()])
def test_invalid_embedding_does_not_create_false_neighbors(db, embedding):
    first = identity(db, embedding=embedding)
    second = identity(db, embedding=embedding)
    assert partitions.assign(db, first.id).id != partitions.assign(db, second.id).id


def test_training_excludes_entire_reserved_video_and_late_legacy_blind_groups(db):
    first, second = identity(db, 0), identity(db, 1)
    group_for(db, first, "validation")
    group_for(db, second)
    same_video = identity(db, 2, video=db.get(Video, first.video_id))
    for record in (first, second, same_video):
        db.add(UserRating(identity_id=record.id, rating_type="score", rating_value="8"))
    db.commit()
    assert personalizer._training_identity_ids(db) == [second.id]
    db.commit()
    reserve(db, first, second)
    assert personalizer._training_identity_ids(db) == []
    assert partitions.assign(db, second.id).quarantined


def test_legacy_blind_creation_reserves_groups_immediately(db):
    first, second = identity(db, 0), identity(db, 1)
    group_for(db, first)
    group_for(db, second)
    blind_annotations.create_session(db, requested_pairs=1)
    assert partitions.excluded_video_ids(db) == {first.video_id, second.video_id}


def test_legacy_rating_quarantines_fresh_group_without_changing_feedback(db):
    record = identity(db)
    group = group_for(db, record, "fresh_test")
    rating = UserRating(identity_id=record.id, rating_type="thumbs", rating_value="up")
    db.add(rating)
    db.flush()
    event = feedback_events.record_rating(db, rating)
    assert partitions.root_group(db, group.id).quarantined
    assert event.exposure_id is None and rating.rating_value == "up"


@pytest.mark.parametrize("mode,choice,ratings,pairs", [
    ("single", "like", 1, 0), ("single", "dislike", 1, 0),
    ("single", "score", 1, 0), ("single", "skip", 0, 0), ("single", "unclear", 0, 0),
    ("pair", "prefer_left", 0, 1), ("pair", "prefer_right", 0, 1),
    ("pair", "both_like", 2, 0), ("pair", "both_dislike", 2, 0),
    ("pair", "tie", 0, 0), ("pair", "unclear", 0, 0), ("pair", "skip", 0, 0),
])
def test_answers_idempotency_and_whole_action_undo(db, mode, choice, ratings, pairs):
    created = exposure(db, mode=mode)
    score = 7 if choice == "score" else None
    first = feedback.answer(db, created.id, choice, score)
    db.commit()
    assert feedback.answer(db, created.id, choice, score) == first
    assert db.query(UserRating).count() == ratings
    assert db.query(PairComparison).count() == pairs
    events = list(db.scalars(select(FeedbackEvent)))
    assert len(events) == max(1, ratings)
    assert all(event.exposure_id == created.id for event in events)
    with pytest.raises(RuntimeError, match="differently"):
        feedback.answer(db, created.id, "skip" if choice != "skip" else "unclear")
    expected = feedback.undo(db, created.id)
    db.commit()
    assert feedback.undo(db, created.id) == expected
    assert feedback.answer(db, created.id, choice, score)["undone"]
    assert db.query(UserRating).count() == 0 and db.query(PairComparison).count() == 0
    assert db.query(FeedbackEvent).count() == 2 * len(events)
    assert feedback_events.latest_undoable_event(db) is None


def test_exposure_pins_stimulus_and_rejects_changed_bytes_without_labels(db):
    created = exposure(db)
    stimulus = db.get(StimulusRevision, created.left_stimulus_id)
    original = feedback.asset(db, created, "left")
    assert hashlib.sha256(original).hexdigest() == stimulus.content_hash
    path = Path(settings.data_dir) / "thumbs" / stimulus.asset_location
    path.write_bytes(b"different synthetic thumbnail")
    with pytest.raises(RuntimeError, match="changed"):
        feedback.answer(db, created.id, "like")
    assert db.query(UserRating).count() == 0 and db.query(FeedbackEvent).count() == 0
    assert feedback.answer(db, created.id, "skip")["answer"] == "skip"


def test_exposure_already_protects_pending_identity_from_rebuild(db):
    created = exposure(db, mode="pair")
    video_ids = {db.get(FaceIdentity, identifier).video_id
                 for identifier in (created.left_identity_id, created.right_identity_id)}
    assert feedback_protection.protected_video_ids(db, list(video_ids)) == video_ids


def test_both_ratings_roll_back_if_second_event_fails(db, monkeypatch):
    created = exposure(db, mode="pair")
    original = feedback_events.record_rating
    calls = []

    def fail_second(session, rating, **kwargs):
        calls.append(rating.id)
        if len(calls) == 2:
            raise RuntimeError("synthetic write failure")
        return original(session, rating, **kwargs)

    monkeypatch.setattr(feedback_events, "record_rating", fail_second)
    with pytest.raises(RuntimeError, match="synthetic"):
        feedback.answer(db, created.id, "both_like")
    db.rollback()
    assert db.query(UserRating).count() == 0 and db.query(FeedbackEvent).count() == 0
    assert db.get(PreferenceExposure, created.id).answer is None


def test_concurrent_same_exposure_is_single_atomic_action(db):
    created = exposure(db, mode="pair")
    engine = db.get_bind()
    barrier = Barrier(2)

    def submit():
        with Session(engine, autoflush=False) as session:
            barrier.wait(timeout=10)
            result = feedback.answer(session, created.id, "both_like")
            session.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = list(executor.map(lambda _: submit(), range(2)))
    assert first == second
    assert db.query(UserRating).count() == 2 and db.query(FeedbackEvent).count() == 2
    assert db.execute(text("PRAGMA foreign_key_check")).all() == []


def test_pair_selection_keeps_partition_and_randomizes_sides(db, monkeypatch):
    records = [identity(db, position) for position in range(4)]
    for record in records:
        group_for(db, record, "validation" if record.id % 2 else "training")
    created = feedback.create(db, mode="pair", source="diverse")
    assert partitions.root_group(db, created.left_group_id).role == partitions.root_group(db, created.right_group_id).role
    assert not created.score_exposure and created.source == "diverse"
    db.rollback()
    monkeypatch.setattr(feedback, "_choose", lambda *arguments: [records[0].id, records[2].id])
    sides = set()
    for _ in range(30):
        created = feedback.create(db, mode="pair")
        sides.add(created.left_identity_id)
    assert sides == {records[0].id, records[2].id}


def test_single_random_sampling_only_observes_selected_candidate(db):
    for position in range(12):
        identity(db, position)
    created = feedback.create(db)
    assert db.query(PreferenceObservation).count() == 1
    assert db.query(PreferenceObservation).one().identity_id == created.left_identity_id


def test_fresh_feedback_stays_reserved_from_legacy_training(db, monkeypatch):
    partitions.initialize(db)
    db.commit()
    monkeypatch.setattr(partitions, "_role", lambda *arguments: "fresh_test")
    record = identity(db)
    created = feedback.create(db)
    assert created.role == "fresh_test"
    feedback.answer(db, created.id, "score", 8)
    db.commit()
    assert personalizer._training_identity_ids(db) == []
    assert not partitions.assign(db, record.id).quarantined


def test_legacy_research_heads_and_training_picker_respect_partition_boundary(db):
    records = [identity(db, position) for position in range(4)]
    for record in records:
        group_for(db, record, "validation" if record is records[0] else "training")
    db.add(PairComparison(winner_identity_id=records[0].id, loser_identity_id=records[1].id))
    db.add(PairComparison(winner_identity_id=records[2].id, loser_identity_id=records[3].id))
    db.commit()
    assert preference_evaluations._training_pairs(db, 0) == [(records[2].id, records[3].id)]
    assert records[0].id not in pairs._isolated_identity_rows(db, 10)


def test_api_omits_predictions_and_global_undo_groups_both_ratings(client, db):
    created = exposure(db, mode="pair")
    response = client.get(f"/api/preference/exposures/{created.id}")
    assert response.status_code == 200
    payload = response.json()
    for side in ("left", "right"):
        assert not {"base_score", "personalized_score", "female_prob_mean", "my_rating"} & payload[side].keys()
        image_response = client.get(payload[side]["rep_thumb"])
        assert image_response.status_code == 200 and image_response.content.startswith(b"synthetic")
    preview = client.get(f"/api/preference/exposures/{created.id}/preview/left")
    assert preview.status_code == 200
    assert "base_score" not in preview.json()["items"][0]
    first = client.post(f"/api/preference/exposures/{created.id}/answer", json={"answer": "both_like"})
    assert first.status_code == 200
    duplicate = client.post(f"/api/preference/exposures/{created.id}/answer", json={"answer": "both_like"})
    assert duplicate.json() == first.json()
    assert client.post(f"/api/preference/exposures/{created.id}/answer", json={"answer": "tie"}).status_code == 409
    undone = client.post("/api/faces/undo")
    assert undone.status_code == 200 and undone.json()["kind"] == "exposure"
    assert db.query(UserRating).count() == 0
    assert client.post("/api/faces/undo").status_code == 404


def test_explicit_selection_cannot_claim_random_blind_source(client, db):
    record = identity(db)
    response = client.post("/api/preference/exposures", json={"identity_ids": [record.id]})
    assert response.status_code == 400
    response = client.post("/api/preference/exposures", json={"identity_ids": [record.id], "source": "browse"})
    assert response.status_code == 201
    assert response.json()["score_exposure"] is True


def test_numeric_validation_and_pair_answer_contract(client, db):
    created = exposure(db)
    url = f"/api/preference/exposures/{created.id}/answer"
    for score in (True, 0, 11, 2.5, "7"):
        assert client.post(url, json={"answer": "score", "score": score}).status_code == 422
    assert client.post(url, json={"answer": "like", "score": 7}).status_code == 400
    assert client.post(url, json={"answer": "prefer_left"}).status_code == 400
    assert client.post(url, json={"answer": "score", "score": 7}).status_code == 200


def test_shared_dataset_consumes_latest_thumbs_and_numeric_labels_separately(db, tmp_path):
    first, second, reserved = identity(db, 0), identity(db, 1), identity(db, 2)
    group_for(db, first)
    group_for(db, second)
    group_for(db, reserved, "validation")
    for record, kind, value in ((first, "thumbs", "up"), (first, "score", "7"),
                                (first, "thumbs", "down"), (reserved, "score", "8")):
        rating = UserRating(identity_id=record.id, rating_type=kind, rating_value=value)
        db.add(rating)
        db.flush()
        feedback_events.record_rating(db, rating)
    db.add(PairComparison(winner_identity_id=first.id, loser_identity_id=second.id))
    db.add(PairComparison(winner_identity_id=first.id, loser_identity_id=reserved.id))
    db.commit()
    corpus = preference_dataset.build(db, tmp_path)
    training = corpus["partitions"]["training"]
    assert training["identity_ids"] == [first.id, second.id]
    assert training["thumbs"].tolist() == [[0, 0, 1]]
    assert training["scores"][0, 1] == pytest.approx(6 / 9)
    assert training["pairs"].tolist() == [[0, 1, 1, 1]]
    assert len(corpus["partitions"]["validation"]["scores"]) == 1
    assert corpus["excluded"]["cross_partition"] == 1
    db.commit()
    assert preference_dataset.build(db, tmp_path)["revision"] == corpus["revision"]


def test_shared_dataset_neutral_events_never_become_dislikes_and_undo_removes_tie(db, tmp_path):
    created = exposure(db, mode="pair")
    feedback.answer(db, created.id, "tie")
    db.commit()
    second = feedback.create(db)
    feedback.answer(db, second.id, "unclear")
    db.commit()
    third = feedback.create(db)
    feedback.answer(db, third.id, "skip")
    db.commit()
    training = preference_dataset.build(db, tmp_path)["partitions"]["training"]
    assert len(training["pairs"]) == 1 and training["pairs"][0, 2] == 0.5
    assert len(training["thumbs"]) == len(training["scores"]) == 0
    db.commit()
    feedback.undo(db, created.id)
    db.commit()
    training = preference_dataset.build(db, tmp_path)["partitions"]["training"]
    assert len(training["pairs"]) == 0


def test_shared_dataset_keeps_prospective_random_labels_out_of_training(db, tmp_path, monkeypatch):
    partitions.initialize(db)
    db.commit()
    monkeypatch.setattr(partitions, "_role", lambda *arguments: "fresh_test")
    record = identity(db)
    created = feedback.create(db)
    feedback.answer(db, created.id, "like")
    db.commit()
    corpus = preference_dataset.build(db, tmp_path)
    assert not corpus["partitions"]["training"]["identity_ids"]
    assert corpus["partitions"]["fresh_test"]["identity_ids"] == [record.id]
    assert corpus["partitions"]["fresh_test"]["thumbs"].tolist() == [[0, 1, 1]]
    db.commit()
    rating = UserRating(identity_id=record.id, rating_type="score", rating_value="8")
    db.add(rating)
    db.flush()
    feedback_events.record_rating(db, rating)
    db.commit()
    corpus = preference_dataset.build(db, tmp_path)
    assert not corpus["partitions"]["training"]["identity_ids"]
    assert not corpus["partitions"]["fresh_test"]["identity_ids"]
    assert corpus["excluded"]["quarantined"] == 2


def test_shared_dataset_excludes_nonrandom_fresh_sampling(db, tmp_path, monkeypatch):
    partitions.initialize(db)
    db.commit()
    monkeypatch.setattr(partitions, "_role", lambda *arguments: "fresh_test")
    identity(db, 0)
    identity(db, 1)
    created = feedback.create(db, mode="pair", source="diverse")
    feedback.answer(db, created.id, "prefer_left")
    db.commit()
    corpus = preference_dataset.build(db, tmp_path)
    assert not corpus["partitions"]["fresh_test"]["identity_ids"]
    assert corpus["excluded"]["not_random_prospective_blind_feedback"] == 1
