"""后台任务 worker（M2 实现）。

设计（docs/ARCHITECTURE.md §3.1、ADR-011）：
- 进程内单 worker 线程 + FIFO 队列，串行执行（MVP 不引入 celery/redis）
- job 表：type/status/done/total/params/result/error
- 状态机：queued → running → done | failed | cancelled
- 启动时 reset_stale_jobs：上次进程遗留的 queued/running 置 failed，
  processing 的视频回退 pending（断点续跑语义）
- 具体处理器在 services/pipeline.py 注册，本模块保持通用
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import traceback
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import session as db_session_mod
from app.db.models import Job, Video, utcnow

log = logging.getLogger("sophos.jobs")

_queue: queue.Queue = queue.Queue()
_lock = threading.Lock()
_worker_started = False

HandlerFn = Callable[[Session, Job, dict], None]
HANDLERS: dict[str, HandlerFn] = {}


def register_handler(job_type: str, fn: HandlerFn) -> None:
    HANDLERS[job_type] = fn


def submit_job(session: Session, job_type: str, params: dict | None = None) -> Job:
    job = Job(type=job_type, status="queued",
              params=json.dumps(params or {}, ensure_ascii=False))
    session.add(job)
    session.commit()
    session.refresh(job)
    _queue.put(job.id)
    return job


def has_active_job(session: Session, job_type: str) -> bool:
    row = session.execute(
        select(Job.id).where(Job.type == job_type,
                             Job.status.in_(("queued", "running"))).limit(1)
    ).scalar_one_or_none()
    return row is not None


def reset_stale_jobs(session: Session) -> int:
    """进程启动时调用：遗留 queued/running 置 failed；processing 视频回 pending。"""
    n = 0
    for job in session.execute(select(Job).where(Job.status.in_(("queued", "running")))).scalars():
        job.status = "failed"
        job.error = "interrupted by process restart"
        job.finished_at = utcnow()
        n += 1
    for video in session.execute(select(Video).where(Video.status == "processing")).scalars():
        video.status = "pending"
        video.status_msg = None
    session.commit()
    return n


def job_detail(job: Job) -> dict:
    return {
        "id": job.id, "type": job.type, "status": job.status,
        "done": job.done, "total": job.total,
        "params": json.loads(job.params) if job.params else {},
        "result": json.loads(job.result) if job.result else None,
        "error": job.error,
        "created_at": job.created_at, "started_at": job.started_at,
        "finished_at": job.finished_at,
    }


def _run_one(job_id: int) -> None:
    session = db_session_mod.SessionLocal()
    try:
        job = session.get(Job, job_id)
        if job is None or job.status != "queued":
            return
        job.status = "running"
        job.started_at = utcnow()
        session.commit()
        params = json.loads(job.params) if job.params else {}
        handler = HANDLERS.get(job.type)
        try:
            if handler is None:
                raise RuntimeError(f"no handler registered for job type '{job.type}'")
            handler(session, job, params)
            job.status = "done"
            job.finished_at = utcnow()
            session.commit()
        except Exception as exc:  # noqa: BLE001 —— 失败落库，worker 线程不退出
            log.exception("job %s (%s) failed", job_id, job.type)
            session.rollback()
            job = session.get(Job, job_id)  # rollback 后重新取行再写失败状态
            job.status = "failed"
            job.error = f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=5)}"
            job.finished_at = utcnow()
            session.commit()
    finally:
        session.close()


def _run_loop() -> None:
    while True:
        job_id = _queue.get()
        try:
            _run_one(job_id)
        except Exception:  # noqa: BLE001 —— 兜底，worker 永不退出
            log.exception("worker loop error on job %s", job_id)


def start_worker() -> None:
    global _worker_started
    with _lock:
        if _worker_started:
            return
        t = threading.Thread(target=_run_loop, name="sophos-worker", daemon=True)
        t.start()
        _worker_started = True
