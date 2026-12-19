"""R1(P5) 视频按库筛选测试：library 参数、/libraries 端点、与 q/status 叠加。"""
import pytest

from app.db.models import Face, FaceIdentity, FaceScore, Video, VideoScore


@pytest.fixture()
def two_libs(db):
    va = Video(path="X:/libA/a.mp4", filename="a.mp4", dir_path="X:/libA",
               size_bytes=1, mtime=1.0, status="done")
    vb = Video(path="X:/libB/b.mp4", filename="b.mp4", dir_path="X:/libB",
               size_bytes=2, mtime=2.0, status="pending")
    vc = Video(path="X:/libB/c.mp4", filename="c.mp4", dir_path="X:/libB",
               size_bytes=3, mtime=3.0, status="done")
    vd = Video(path="X:/libB/sub/d.mp4", filename="d.mp4", dir_path="X:/libB/sub",
               size_bytes=4, mtime=4.0, status="done")
    db.add_all([va, vb, vc, vd])
    db.commit()
    return va, vb, vc, vd


def test_library_filter(client, two_libs):
    va, vb, vc, vd = two_libs
    body = client.get("/api/videos", params={"library": "X:/libB"}).json()
    assert body["total"] == 3
    assert {i["id"] for i in body["items"]} == {vb.id, vc.id, vd.id}

    body = client.get("/api/videos", params={"library": "X:/libA"}).json()
    assert body["total"] == 1 and body["items"][0]["id"] == va.id

    # 不存在的库 → 0（精确匹配，非子串）
    assert client.get("/api/videos", params={"library": "X:/lib"}).json()["total"] == 0


def test_library_combined_with_q_and_status(client, two_libs):
    va, vb, vc, vd = two_libs
    r = client.get("/api/videos", params={"library": "X:/libB", "status": "done"})
    assert {i["id"] for i in r.json()["items"]} == {vc.id, vd.id}


def test_library_directory_input_filters_children(client, two_libs):
    va, vb, _vc, vd = two_libs
    body = client.get("/api/videos", params={"library": "X:/libB/sub"}).json()
    assert body["total"] == 1 and body["items"][0]["id"] == vd.id

    body = client.get("/api/videos", params={"library": "X:\\libB\\sub"}).json()
    assert body["total"] == 1 and body["items"][0]["id"] == vd.id

    body = client.get("/api/videos", params={"library": "X:/libB/"}).json()
    assert body["total"] == 3

    body = client.get("/api/videos", params={"library": "X:/libA/sub"})
    assert body.json()["total"] == 0
    assert va.id not in {item["id"] for item in body.json().get("items", [])}

    r = client.get("/api/videos", params={"library": "X:/libB", "q": "b"})
    assert {i["id"] for i in r.json()["items"]} == {vb.id}

    r = client.get("/api/videos", params={"library": "X:/libA", "q": "b"})
    assert r.json()["total"] == 0


def test_libraries_endpoint(client, two_libs):
    body = client.get("/api/videos/libraries")
    assert body.status_code == 200
    assert body.json()["libraries"] == ["X:/libA", "X:/libB"]


def test_video_api_exposes_score_source(client, db, two_libs):
    va, _, _, _ = two_libs
    face = Face(video_id=va.id, quality_score=0.8)
    db.add(face)
    db.flush()
    identity = FaceIdentity(video_id=va.id, n_samples=1, rep_face_id=face.id)
    db.add(identity)
    db.flush()
    face.identity_id = identity.id
    db.add(FaceScore(identity_id=identity.id, base_score=70, base_model_version="scut-v1"))
    db.add(VideoScore(video_id=va.id, final_score=72.0, base_final=70.0,
                      personalized_final=None, identity_count=1,
                      score_model_version="base:scut-v1:run:7"))
    db.commit()
    item = client.get("/api/videos").json()["items"][0]
    assert item["score_source"] == "base:scut-v1:run:7"
