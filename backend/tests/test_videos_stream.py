"""视频列表/详情/Range 流式播放测试（M2）；R1 追加播放三档（ADR-015）。"""
import subprocess

import pytest

from app.db.models import Video
from app.services.frame_sampler import locate_ffmpeg

FFMPEG = locate_ffmpeg() is not None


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


# ---------------- R1(P4)：播放三档（ADR-015） ----------------

def _synth(path, args):
    cmd = [str(locate_ffmpeg()), "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=1"]
    cmd += args + [str(path)]
    subprocess.run(cmd, check=True, capture_output=True)


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg not available")
def test_stream_remux_h264_aac_mkv(client, db, tmp_path):
    """h264+aac mkv：编码兼容容器不兼容 → remux 档，fMP4 输出 + 模式头。"""
    mkv = tmp_path / "h264.mkv"
    _synth(mkv, ["-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                 "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac"])
    v = _add_video(db, mkv, "h264.mkv", mkv.stat().st_size)
    r = client.get(f"/api/videos/{v.id}/stream")
    assert r.status_code == 200
    assert r.headers["x-sophos-stream-mode"] == "remux"
    assert r.headers["content-type"].startswith("video/mp4")
    assert b"ftyp" in r.content[:32]  # fMP4 魔数


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg not available")
def test_stream_transcode_mpeg4_mkv(client, db, tmp_path):
    """mpeg4 mkv：编码不兼容 → transcode 档（低分辨率控 CPU）。"""
    mkv = tmp_path / "mpeg4.mkv"
    _synth(mkv, ["-c:v", "mpeg4", "-q:v", "20"])
    v = _add_video(db, mkv, "mpeg4.mkv", mkv.stat().st_size)
    r = client.get(f"/api/videos/{v.id}/stream")
    assert r.status_code == 200
    assert r.headers["x-sophos-stream-mode"] == "transcode"
    assert b"ftyp" in r.content[:32]
    # 探测结果应回写 DB（播放期再试口径）
    db.expire_all()
    assert db.get(Video, v.id).vcodec == "mpeg4"


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg not available")
def test_stream_transcode_disabled_falls_back_415(client, db, tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "transcode_enabled", False)
    mkv = tmp_path / "h264.mkv"
    _synth(mkv, ["-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                 "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac"])
    v = _add_video(db, mkv, "h264.mkv", mkv.stat().st_size)
    r = client.get(f"/api/videos/{v.id}/stream")
    assert r.status_code == 415
    assert r.json()["code"] == "FORMAT_UNSUPPORTED"
    # 白名单容器不受开关影响（M2 行为保留）
    mp4 = tmp_path / "ok.mp4"
    _synth(mp4, ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"])
    v2 = _add_video(db, mp4, "ok.mp4", mp4.stat().st_size)
    r2 = client.get(f"/api/videos/{v2.id}/stream")
    assert r2.status_code == 200
    assert r2.headers["x-sophos-stream-mode"] == "direct"


def test_stream_mode_field_in_list(client, db, tmp_path):
    """列表项含 stream_mode 与 dir_path（前端库下拉/播放提示用）。"""
    mkv = tmp_path / "x.mkv"
    mkv.write_bytes(b"z" * 16)
    v = _add_video(db, mkv, "x.mkv", 16)
    items = client.get("/api/videos").json()["items"]
    row = next(i for i in items if i["id"] == v.id)
    assert row["stream_mode"] == "unsupported"  # 假文件：探测失败且容器不在白名单
    assert row["dir_path"] == str(mkv.parent)
