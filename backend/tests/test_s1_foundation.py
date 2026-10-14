"""S1：反馈保全与不可变事件映射回归。"""
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.db.migrations import ensure_s1_foundation
from app.db.models import (AnalysisFace, Base, FaceIdentity, FeedbackEvent,
                          FeedbackSubject, PairComparison, UserRating, Video)


def _legacy_engine(tmp_path, with_thumb: bool):
    engine = create_engine(f"sqlite:///{(tmp_path / 'legacy.db').as_posix()}")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO video(path,filename,dir_path,status,size_bytes,duration_sec,created_at,updated_at) "
            "VALUES ('/v/a.mp4','a.mp4','/v','done',123,12.5,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"))
        conn.execute(text(
            "INSERT INTO face_identity(video_id,rep_face_id,n_samples,occluded,created_at,updated_at) "
            "VALUES (1,NULL,0,0,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"))
        conn.execute(text(
            "INSERT INTO user_rating(identity_id,rating_type,rating_value,created_at) "
            "VALUES (1,'score','8','2026-01-01T00:00:00Z')"))
        conn.execute(text(
            "INSERT INTO pair_comparison(winner_identity_id,loser_identity_id,created_at) "
            "VALUES (1,1,'2026-01-01T00:00:01Z')"))
        conn.execute(text(
            "INSERT INTO analysis_face(token,face_index,embedding,base_score,rep_quality,created_at) "
            "VALUES ('123456789012',0,NULL,70.0,0.5,'2026-01-01T00:00:02Z')"))
        conn.execute(text(
            "INSERT INTO user_rating(identity_id,rating_type,rating_value,created_at) "
            "VALUES (-1,'thumbs','up','2026-01-01T00:00:03Z')"))
    if with_thumb:
        thumb = tmp_path / "data" / "thumbs" / "000" / "1.jpg"
        thumb.parent.mkdir(parents=True)
        thumb.write_bytes(b"immutable-thumbnail")
        analysis_thumb = tmp_path / "data" / "analyze" / "123456789012" / "face_0.jpg"
        analysis_thumb.parent.mkdir(parents=True)
        analysis_thumb.write_bytes(b"analysis-thumbnail")
    return engine


def test_s1_backfill_preserves_legacy_feedback(tmp_path):
    engine = _legacy_engine(tmp_path, with_thumb=True)
    report = ensure_s1_foundation(engine, base_path=tmp_path / "data")
    assert report == {
        "media_sources": 1, "source_revisions": 1, "subjects": 2,
        "stimuli": 2, "events": 3, "unavailable_stimuli": 0,
    }
    with engine.connect() as conn:
        assert conn.execute(text("PRAGMA quick_check")).scalar() == "ok"
        stimuli = {
            row[0]: row[1:]
            for row in conn.execute(text(
                "SELECT id,content_hash,available FROM stimulus_revision"))}
        events = conn.execute(text(
            "SELECT event_type,event_value,subject_id,stimulus_id,"
            "other_subject_id,other_stimulus_id FROM feedback_event "
            "ORDER BY id")).all()
    assert all(len(content_hash) == 64 and available == 1
               for content_hash, available in stimuli.values())
    assert events[0][0:2] == ("score", "8")
    assert events[1][0:2] == ("thumbs", "up")
    assert events[2][0:2] == ("pair", "prefer")
    assert events[1][3] in stimuli and events[1][5] is None
    assert events[2][3] in stimuli and events[2][5] in stimuli


def test_s1_backfill_is_idempotent(tmp_path):
    engine = _legacy_engine(tmp_path, with_thumb=True)
    ensure_s1_foundation(engine, base_path=tmp_path / "data")
    report = ensure_s1_foundation(engine, base_path=tmp_path / "data")
    assert report == {
        "media_sources": 0, "source_revisions": 0, "subjects": 0,
        "stimuli": 0, "events": 0, "unavailable_stimuli": 0,
    }


def test_s1_missing_stimulus_is_explicit(tmp_path):
    engine = _legacy_engine(tmp_path, with_thumb=False)
    report = ensure_s1_foundation(engine, base_path=tmp_path / "data")
    assert report["unavailable_stimuli"] == 2
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT content_hash,available FROM stimulus_revision")).all()
    assert rows == [("stimulus_unavailable", 0), ("stimulus_unavailable", 0)]


def test_s1_orphan_analysis_rating_is_recoverable(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'orphan.db').as_posix()}")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO user_rating(identity_id,rating_type,rating_value,created_at) "
            "VALUES (-99,'score','7','2026-01-01T00:00:00Z')"))
    report = ensure_s1_foundation(engine, base_path=tmp_path / "data")
    assert report["subjects"] == 1 and report["events"] == 1
    with engine.connect() as conn:
        event = conn.execute(text(
            "SELECT subject_id,stimulus_id FROM feedback_event")).one()
        subject = conn.execute(text(
            "SELECT subject_type,legacy_analysis_face_id "
            "FROM feedback_subject")).one()
        assert subject == ("analysis_face_unresolved", 99)
        assert event[1] is not None
        assert conn.execute(text(
            "SELECT available FROM stimulus_revision WHERE id=:id"),
            {"id": event[1]}).scalar() == 0

    analysis_thumb = tmp_path / "data" / "analyze" / "123456789012" / "face_0.jpg"
    analysis_thumb.parent.mkdir(parents=True)
    analysis_thumb.write_bytes(b"restored-analysis-thumbnail")
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO analysis_face(token,face_index,base_score,rep_quality,created_at) "
            "VALUES ('123456789012',0,70.0,0.5,'2026-01-01T00:00:01Z')"))
    report = ensure_s1_foundation(engine, base_path=tmp_path / "data")
    assert report == {"media_sources": 0, "source_revisions": 0, "subjects": 0,
                      "stimuli": 1, "events": 0, "unavailable_stimuli": 0}
    with engine.connect() as conn:
        subject = conn.execute(text(
            "SELECT subject_type,legacy_analysis_face_id FROM feedback_subject")).one()
        stimulus_id = conn.execute(text(
            "SELECT stimulus_id FROM feedback_event")).scalar()
        assert subject == ("analysis_face", 1)
        assert conn.execute(text(
            "SELECT available,length(content_hash) FROM stimulus_revision WHERE id=:id"),
            {"id": stimulus_id}).one() == (1, 64)


def test_s1_incremental_feedback_catches_up(tmp_path):
    engine = _legacy_engine(tmp_path, with_thumb=True)
    ensure_s1_foundation(engine, base_path=tmp_path / "data")
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO user_rating(identity_id,rating_type,rating_value,created_at) "
            "VALUES (1,'thumbs','up','2026-01-02T00:00:00Z')"))
    report = ensure_s1_foundation(engine, base_path=tmp_path / "data")
    assert report["events"] == 1
    with engine.connect() as conn:
        assert conn.execute(text(
            "SELECT count(*) FROM feedback_event")).scalar() == 4


def test_s1b_current_writes_and_undo_are_event_revisional(client, db, tmp_path):
    video = Video(path="/v/b.mp4", filename="b.mp4", dir_path="/v",
                  status="done", created_at="2026-01-01T00:00:00Z",
                  updated_at="2026-01-01T00:00:00Z")
    db.add(video)
    db.flush()
    identities = []
    for _ in range(3):
        identity = FaceIdentity(
            video_id=video.id, n_samples=1, occluded=0,
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z")
        db.add(identity)
        db.flush()
        identities.append(identity.id)
    db.commit()
    ensure_s1_foundation(db.get_bind(), base_path=tmp_path / "data")

    a, b, c = identities
    assert client.post(f"/api/faces/{a}/rating", json={
        "type": "score", "value": 8}).status_code == 200
    assert client.post("/api/faces/pair/compare", json={
        "winner_id": b, "loser_id": c}).status_code == 200
    assert db.query(FeedbackEvent).count() == 2
    assert {e.event_type for e in db.query(FeedbackEvent)} == {"score", "pair"}

    undo_response = client.post("/api/faces/undo")
    undone = undo_response.json()
    assert undone == {"kind": "pair", "winner_id": b, "loser_id": c}
    events = db.query(FeedbackEvent).order_by(FeedbackEvent.id).all()
    assert [(e.event_type, e.replaces_event_id) for e in events] == [
        ("score", None), ("pair", None), ("undo:pair", events[1].id)]
    assert db.query(PairComparison).count() == 0
    assert db.query(UserRating).count() == 1
    undo_response = client.post("/api/faces/undo")
    undone = undo_response.json()
    assert undone["kind"] == "rating" and undone["identity_id"] == a
    assert db.query(FeedbackEvent).filter(
        FeedbackEvent.event_type == "undo:score").count() == 1
    assert db.query(UserRating).count() == 0

    assert client.post("/api/faces/pair/compare", json={
        "winner_id": b, "loser_id": c}).status_code == 200
    assert client.post(f"/api/faces/{a}/rating", json={
        "type": "score", "value": 9}).status_code == 200
    pair_ids = [event.legacy_pair_id for event in db.query(FeedbackEvent)
                .filter(FeedbackEvent.event_type == "pair")]
    rating_ids = [event.legacy_rating_id for event in db.query(FeedbackEvent)
                  .filter(FeedbackEvent.event_type == "score")]
    assert len(pair_ids) == len(set(pair_ids)) == 2
    assert len(rating_ids) == len(set(rating_ids)) == 2


def test_s1c_analysis_feedback_gets_explicit_subject(client, db, tmp_path):
    face = AnalysisFace(token="123456789012", face_index=0,
                        embedding=b"x", base_score=70.0, rep_quality=0.5,
                        created_at="2026-01-01T00:00:00Z")
    db.add(face)
    db.commit()
    ensure_s1_foundation(db.get_bind(), base_path=tmp_path / "data")
    assert client.post("/api/analyze/123456789012/face_0/rating", json={
        "type": "score", "value": 8}).status_code == 200
    rating = db.query(UserRating).one()
    assert rating.identity_id == -face.id
    subject = db.query(FeedbackSubject).one()
    assert subject.subject_type == "analysis_face"
    assert subject.legacy_analysis_face_id == face.id
    event = db.query(FeedbackEvent).one()
    assert event.event_type == "score" and event.subject_id == subject.id
    assert event.source == "current"
