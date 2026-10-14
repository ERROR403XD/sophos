import json
from sqlalchemy import inspect

from app.db.models import (BlindAnnotationPair, BlindAnnotationSession,
                           FeedbackEvent, Face, FaceIdentity, FaceScore,
                           UserRating, Video)
from app.services import blind_annotations


def _identity(db, video_id, updated_at=None, base_score=70.0, quality=0.5):
    identity = FaceIdentity(video_id=video_id, n_samples=1, updated_at=updated_at)
    db.add(identity)
    db.flush()
    face = Face(video_id=video_id, identity_id=identity.id, timestamp_sec=1.0,
                quality_score=quality, thumb_path=f"test/{identity.id}.jpg")
    db.add(face)
    identity.rep_face_id = face.id
    db.add(FaceScore(identity_id=identity.id, base_score=base_score,
                     personalized_score=base_score + 10.0))
    return identity


def _prepare(db, count=4):
    video = Video(path=f"/tmp/blind-{count}.mp4", filename=f"blind-{count}.mp4",
                  dir_path="/tmp", status="done", duration_sec=10.0)
    db.add(video)
    db.flush()
    identities = [_identity(db, video.id, updated_at=f"2026-10-11T00:00:0{i}")
                  for i in range(count)]
    db.commit()
    return identities


def test_blind_session_api_hides_scores_and_answers_once(client, db):
    _prepare(db, 4)
    inspector = inspect(db.get_bind())
    assert inspector.has_table(BlindAnnotationSession.__tablename__)
    assert inspector.has_table(BlindAnnotationPair.__tablename__)

    created = client.post("/api/blind/sessions", json={"pair_count": 3})
    assert created.status_code == 201
    session = created.json()
    assert session["progress"] == {"total": 3, "pending": 3, "answered": 0,
                                   "skipped": 0, "prefer_left": 0,
                                   "prefer_right": 0, "tie": 0, "unclear": 0}
    next_response = client.get(f"/api/blind/sessions/{session['id']}/next").json()
    pair = next_response["pair"]
    serialized = json.dumps(pair).lower()
    assert "base_score" not in serialized
    assert "personalized_score" not in serialized
    assert "my_rating" not in serialized
    assert pair["left"]["id"] != pair["right"]["id"]

    answer = client.post(f"/api/blind/pairs/{pair['id']}/answer",
                         json={"answer": "prefer_right"})
    assert answer.status_code == 200
    assert answer.json()["answer"] == "prefer_right"
    assert answer.json()["session"]["progress"]["answered"] == 1
    assert client.post(f"/api/blind/pairs/{pair['id']}/answer",
                       json={"answer": "tie"}).status_code == 409
    assert db.query(FeedbackEvent).count() == 0


def test_blind_answers_are_distinct_and_do_not_enter_training(db):
    _prepare(db, 4)
    session = blind_annotations.create_session(db, requested_pairs=4)
    answers = ["prefer_left", "prefer_right", "tie", "unclear"]
    for answer in answers:
        pair = blind_annotations.next_pair(db, session.id)
        assert pair is not None
        resolved = blind_annotations.answer_pair(db, pair.id, answer)
        assert resolved.status == "answered"
        assert resolved.answer == answer
    assert session.status == "completed"
    rows = db.query(BlindAnnotationPair).order_by(BlindAnnotationPair.id).all()
    assert [row.answer for row in rows] == answers
    assert blind_annotations.next_pair(db, session.id) is None
    assert db.query(FeedbackEvent).count() == 0


def test_blind_skip_completes_and_rejects_invalid_answer(client, db):
    _prepare(db, 2)
    session = client.post("/api/blind/sessions", json={"pair_count": 1}).json()
    pair = client.get(f"/api/blind/sessions/{session['id']}/next").json()["pair"]
    assert client.post(f"/api/blind/pairs/{pair['id']}/answer",
                       json={"answer": "bad"}).status_code == 400
    response = client.post(f"/api/blind/pairs/{pair['id']}/answer",
                           json={"answer": "skip"})
    assert response.status_code == 200
    assert response.json()["status"] == "skipped"
    assert response.json()["session"]["status"] == "completed"
    assert response.json()["session"]["progress"]["skipped"] == 1
    assert client.get(f"/api/blind/sessions/{session['id']}/next").json()["pair"] is None


def test_blind_stratified_sampling_records_coverage_without_leaking_scores(client, db):
    video = Video(path="/tmp/blind-strata.mp4", filename="blind-strata.mp4",
                  dir_path="/source-a", status="done", duration_sec=10.0)
    db.add(video)
    db.flush()
    parameters = [
        (30.0, 0.2, False), (50.0, 0.4, False), (70.0, 0.7, True),
        (90.0, 0.9, True),
    ]
    for base_score, quality, rated in parameters:
        identity = _identity(db, video.id, base_score=base_score, quality=quality)
        if rated:
            db.add(UserRating(identity_id=identity.id, rating_type="score",
                              rating_value="7"))
    db.commit()

    response = client.post("/api/blind/sessions", json={
        "pair_count": 6, "strategy": "stratified"})
    assert response.status_code == 201
    session = response.json()
    assert session["strategy"] == "stratified"
    next_pair = client.get(f"/api/blind/sessions/{session['id']}/next").json()["pair"]
    assert json.dumps(next_pair).lower().find("score") == -1
    answer = client.post(f"/api/blind/pairs/{next_pair['id']}/answer",
                         json={"answer": "tie"})
    assert answer.status_code == 200
    manifest = json.loads(db.get(BlindAnnotationSession, session["id"]).manifest)
    assert manifest["sampling_version"] == "blind-stratified-v1"
    labels = set(manifest["strata"].values())
    assert any("coverage=rated" in label for label in labels)
    assert any("coverage=unrated" in label for label in labels)
    assert db.query(FeedbackEvent).count() == 0


def test_blind_evaluation_identities_do_not_enter_training_set(db):
    identities = _prepare(db, 2)
    session = blind_annotations.create_session(db, requested_pairs=1)
    pair = blind_annotations.next_pair(db, session.id)
    blind_annotations.answer_pair(db, pair.id, "prefer_left")
    db.add(UserRating(identity_id=identities[0].id, rating_type="score",
                      rating_value="8"))
    db.add(UserRating(identity_id=identities[1].id, rating_type="score",
                      rating_value="9"))
    db.commit()

    from app.services.personalizer import _training_identity_ids
    assert identities[0].id not in _training_identity_ids(db)
    assert identities[1].id not in _training_identity_ids(db)
