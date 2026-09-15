"""视频列表/详情/Range 流式播放测试（M2）。"""
import pytest

from app.db.models import Video


@pytest.fixture()
def video_file(tmp_path):
    f = tmp_path / "movie.mp4"
    content = bytes(range(256)) * 8  # 2048 字节伪数据（Range 语义与内容无关）
    f.write_bytes(content)
    return f, content


def _add_video(db, path, filename, size):
    v = Video(path=str(path), filename=filename, dir_path=str(path.parent),
              size_bytes=size, mtime=path.stat().st_mtime, status="done")
    db.add(v)
    db.commit()
    db.refresh(v)
    return v


def test_list_filter_and_detail(client, db, tmp_path, video_file):
    f, content = video_file
    v = _add_video(db, f, "movie.mp4", len(content))

    body = client.get("/api/videos", params={"q": "movie"}).json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == v.id

    assert client.get("/api/videos", params={"q": "none"}).json()["total"] == 0

    detail = client.get(f"/api/videos/{v.id}").json()
    assert detail["filename"] == "movie.mp4"
    assert detail["final_score"] is None

    assert client.get("/api/videos/9999").status_code == 404


def test_stream_range_and_full(client, db, video_file):
    f, content = video_file
    v = _add_video(db, f, "movie.mp4", len(content))

    r = client.get(f"/api/videos/{v.id}/stream", headers={"Range": "bytes=0-99"})
    assert r.status_code == 206
    assert r.content == content[:100]
    assert r.headers["content-range"] == f"bytes 0-99/{len(content)}"

    full = client.get(f"/api/videos/{v.id}/stream")
    assert full.status_code == 200
    assert full.content == content


def test_stream_unsupported_and_missing(client, db, tmp_path):
    mkv = tmp_path / "x.mkv"
    mkv.write_bytes(b"z" * 16)
    v = _add_video(db, mkv, "x.mkv", 16)
    r = client.get(f"/api/videos/{v.id}/stream")
    assert r.status_code == 415
    assert r.json()["code"] == "FORMAT_UNSUPPORTED"

    mp4 = tmp_path / "gone.mp4"
    mp4.write_bytes(b"y" * 16)
    v2 = _add_video(db, mp4, "gone.mp4", 16)
    mp4.unlink()
    assert client.get(f"/api/videos/{v2.id}/stream").status_code == 404
