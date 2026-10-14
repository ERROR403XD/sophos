"""运行时设置 API + process 分批启动测试（R5，ADR-022/023）；R6.3 自动化设置。"""
import pathlib

import pytest
from sqlalchemy import select, text

from app.db.models import Video


def test_settings_defaults_and_roundtrip(client):
    body = client.get("/api/settings").json()["settings"]
    assert body["process_batch_size"] == 4
    assert body["max_faces_per_person"] == 3  # R5：宁缺毋滥后同一视频同一人最多 3 张

    r = client.put("/api/settings", json={
        "process_batch_size": 2, "max_faces_per_person": 0})
    assert r.status_code == 200
    body = r.json()["settings"]
    assert body["process_batch_size"] == 2
    assert body["max_faces_per_person"] == 0  # 0 = 不限制
    assert client.get("/api/settings").json()["settings"]["max_faces_per_person"] == 0


def test_settings_validation(client):
    for payload in (
        {"process_batch_size": 0},            # 低于下限
        {"process_batch_size": "8"},          # 字符串
        {"max_faces_per_person": True},       # bool 是 int 子类，拒绝
        {"max_faces_per_person": 501},        # 超上限
        {"unknown_key": 1},                   # 白名单外
    ):
        r = client.put("/api/settings", json=payload)
        assert r.status_code == 400, payload
        assert r.json()["code"] == "INVALID_SETTING"


def test_prefer_isolated_training_pairs_setting(client):
    body = client.get("/api/settings").json()["settings"]
    assert body["prefer_isolated_training_pairs"] is True

    r = client.put("/api/settings", json={"prefer_isolated_training_pairs": False})
    assert r.status_code == 200
    assert r.json()["settings"]["prefer_isolated_training_pairs"] is False

    r = client.put("/api/settings", json={"prefer_isolated_training_pairs": "false"})
    assert r.status_code == 400


def _add_video(db, tmp_path, name, status="pending"):
    v = Video(path=str(tmp_path / name), filename=name,
              dir_path=str(tmp_path), status=status)
    db.add(v)
    db.commit()
    return v.id


def test_process_start_batches_by_runtime_setting(client, db, tmp_path):
    """process/start 按运行时批大小提交第一批并下发 total_batches。"""
    for i in range(5):
        _add_video(db, tmp_path, f"v{i}.mp4")
    client.put("/api/settings", json={"process_batch_size": 2})

    r = client.post("/api/process/start")
    assert r.status_code == 202
    job = r.json()["job"]
    assert job["params"]["video_ids"] == [1, 2]
    assert job["params"]["chain"] is True
    assert job["params"]["total_batches"] == 3


def test_process_start_no_pending(client, db):
    r = client.post("/api/process/start")
    assert r.status_code == 409
    assert r.json()["code"] == "NO_PENDING_VIDEOS"


def test_process_reprocess_marks_eligible_videos(client, db, tmp_path):
    done_id = _add_video(db, tmp_path, "done.mp4", status="done")
    missing_id = _add_video(db, tmp_path, "missing.mp4", status="done")
    db.get(Video, missing_id).status = "missing"
    db.commit()

    r = client.post("/api/process/reprocess", json={"video_ids": [done_id, missing_id]})
    assert r.status_code == 202
    job = r.json()["job"]
    assert job["params"]["video_ids"] == [done_id]
    assert job["params"]["reprocess"] is True
    assert db.get(Video, done_id).status == "pending"


def test_process_reprocess_rejects_empty_and_active(client, db, tmp_path):
    assert client.post("/api/process/reprocess", json={"video_ids": []}).status_code == 422
    first_id = _add_video(db, tmp_path, "first.mp4", status="done")
    assert client.post("/api/process/reprocess", json={"video_ids": [first_id]}).status_code == 202
    done_id = _add_video(db, tmp_path, "done.mp4", status="done")
    r = client.post("/api/process/reprocess", json={"video_ids": [done_id]})
    assert r.status_code == 409
    assert r.json()["code"] == "JOB_RUNNING"


def test_max_faces_per_person_effective_in_pipeline(client, db):
    """cap 面容上限经 runtime_settings 生效（pipeline 读取口径）。"""
    from app.services import pipeline, runtime_settings

    runtime_settings.set_values(db, {"max_faces_per_person": 3})
    assert pipeline.runtime_settings.get_value(db, "max_faces_per_person") == 3


# ---------------- 自动扫描/处理与训练门禁 ----------------

def test_settings_new_automation_keys(client, db):
    from app.services import runtime_settings

    body = client.get("/api/settings").json()["settings"]
    assert body["auto_scan_enabled"] is False
    assert body["auto_scan_time"] == "03:00"
    assert body["auto_process_enabled"] is False
    assert body["gender_selection"] == "female"

    r = client.put("/api/settings", json={
        "auto_scan_enabled": True,
        "auto_scan_time": "07:30",
        "auto_process_enabled": True,
        "gender_selection": "male",
    })
    assert r.status_code == 200
    body = r.json()["settings"]
    assert body["auto_scan_enabled"] is True
    assert body["auto_scan_time"] == "07:30"
    assert body["auto_process_enabled"] is True
    assert body["gender_selection"] == "male"

    # 类型/校验：bool 键拒绝整数、int 键拒绝 bool、时刻必须 HH:mm
    for payload in (
        {"auto_scan_enabled": 1},
        {"auto_process_enabled": "yes"},
        {"auto_scan_time": "25:00"},
        {"auto_scan_time": "7:30"},
        {"auto_scan_time": "07:5"},
        {"auto_scan_time": 730},
        {"gender_selection": "woman"},
    ):
        r = client.put("/api/settings", json=payload)
        assert r.status_code == 400, payload


def test_rebuild_faces_submits_batch_and_marks_pending(client, db, tmp_path, monkeypatch):
    first_id = _add_video(db, tmp_path, "first.mp4", status="done")
    second_id = _add_video(db, tmp_path, "second.mp4", status="done")
    client.put("/api/settings", json={"process_batch_size": 1})

    # 此测试验证入队状态，阻止真实 worker 抢先把视频改成 processing。
    import threading
    from app.services import jobs
    release = threading.Event()
    monkeypatch.setitem(jobs.HANDLERS, "process", lambda *_: release.wait(5))
    try:
        r = client.post("/api/process/rebuild-faces")
        assert r.status_code == 202
        body = r.json()
        assert body["total_videos"] == 2
        assert body["job"]["params"]["video_ids"] == [first_id]
        assert body["job"]["params"]["rebuild"] is True
        assert body["job"]["params"]["force_refresh"] is True
        assert db.get(Video, first_id).status == "pending"
        assert db.get(Video, second_id).status == "pending"
    finally:
        release.set()


def test_rebuild_faces_skips_videos_with_feedback(client, db, tmp_path):
    from app.db.models import FaceIdentity, UserRating

    protected_id = _add_video(db, tmp_path, "protected.mp4", status="done")
    rebuild_id = _add_video(db, tmp_path, "rebuild.mp4", status="done")
    identity = FaceIdentity(video_id=protected_id, n_samples=1)
    db.add(identity)
    db.flush()
    db.add(UserRating(identity_id=identity.id, rating_type="absolute",
                      rating_value="8"))
    db.commit()

    response = client.post("/api/process/rebuild-faces")

    assert response.status_code == 202
    body = response.json()
    assert body["total_videos"] == 1
    assert body["protected_videos"] == 1
    assert body["job"]["params"]["video_ids"] == [rebuild_id]
    assert db.get(Video, protected_id).status == "done"
    assert db.get(Video, rebuild_id).status == "pending"


def test_rebuild_faces_rejects_active(client, db, tmp_path):
    _add_video(db, tmp_path, "first.mp4", status="done")
    client.put("/api/settings", json={"process_batch_size": 1})
    assert client.post("/api/process/rebuild-faces").status_code == 202
    _add_video(db, tmp_path, "second.mp4", status="done")
    r = client.post("/api/process/rebuild-faces")
    assert r.status_code == 409
    assert r.json()["code"] == "JOB_RUNNING"


def test_feedback_does_not_autotrain(client, db):
    """2.0 门禁：反馈只记录，训练必须由训练页显式提交。"""
    from app.db.models import FaceIdentity
    from app.services.jobs import has_active_job

    vid = _add_video(db, pathlib.Path("."), "seed.mp4", status="done")
    ident = FaceIdentity(video_id=vid, n_samples=1)
    db.add(ident)
    db.commit()
    other = FaceIdentity(video_id=vid, n_samples=1)
    db.add(other)
    db.commit()

    assert client.post("/api/faces/pair/compare", json={
        "winner_id": ident.id, "loser_id": other.id}).status_code == 200
    assert client.post(f"/api/faces/{ident.id}/rating", json={
        "type": "thumbs", "value": "up"}).status_code == 200

    assert not has_active_job(db, "train")


def test_automation_tick_daily_scan_and_process(client, db, tmp_path, monkeypatch):
    """automation.tick：每日定时扫描（当天未触发过才发）+ pending 自动处理首批。"""
    import time as _time

    from app.services import automation, runtime_settings
    from app.services.jobs import has_active_job

    runtime_settings.set_values(db, {
        "auto_scan_enabled": True,
        "auto_scan_time": "00:00",  # 任何时刻都已"过点" → 当天首次 tick 必触发
        "auto_process_enabled": True,
    })
    _add_video(db, tmp_path, "p1.mp4")  # pending → 自动处理目标

    actions = automation.tick()
    db.commit()
    assert actions.get("scan") is True      # 当天尚未触发 → 扫描
    assert actions.get("process") is True   # pending → 提交处理首批
    assert has_active_job(db, "scan") and has_active_job(db, "process")

    # 今天已触发 → 不再重复扫描；process 已有任务 → 不重复提交
    actions2 = automation.tick()
    assert not actions2.get("scan") and not actions2.get("process")

    # 等 worker 排干（tick 与单 worker 排干任务有竞态，scan 仍在队列会被跳过），
    # 再把"上次触发日期"清成过去（模拟跨天）→ 再次扫描
    deadline = _time.time() + 15.0
    while _time.time() < deadline and (has_active_job(db, "scan") or has_active_job(db, "process")):
        _time.sleep(0.1)
    db.execute(text("update kv_setting set value = '2000-01-01' where key = 'last_auto_scan_date'"))
    db.commit()
    actions3 = automation.tick()
    assert actions3.get("scan") is True


def test_is_scan_due_pure():
    from datetime import datetime

    from app.services.automation import _is_scan_due

    now = datetime(2026, 9, 19, 7, 30)
    assert _is_scan_due(now, "07:30", "")                # 到点未触发 → 触发
    assert not _is_scan_due(now, "07:30", "2026-09-19")  # 今天已触发
    assert not _is_scan_due(now, "23:00", "")            # 未到配置时刻
    assert _is_scan_due(now, "03:00", "2026-09-18")      # 错过后当天补跑一次
    # 跨天：昨天触发过，今天 0 点刚过且配置 00:00 → 触发
    assert _is_scan_due(datetime(2026, 9, 19, 0, 0), "00:00", "2026-09-18")
