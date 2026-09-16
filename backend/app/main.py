"""Sophos 后端入口（M3 装配）。

装配内容：config → 数据库初始化（九张表）→ 遗留任务清理 → 工作目录播种
→ 任务处理器注册 → worker 启动 → API 路由 → thumbs 静态托管。
frontend/dist 静态托管在 M5 接入。
"""
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app import APP_VERSION
from app.api import (faces, health, jobs as jobs_api, process, ratings, scan,
                     train, videos, workdirs)
from app.config import settings
from app.db import session as db_session_mod
from app.db.session import init_engine
from app.services import jobs as jobsvc
from app.services import pipeline
from app.services.kv import seed_work_dirs_from_env

log = logging.getLogger("sophos")


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_engine(settings)
    thumbs_dir = Path(settings.data_dir) / "thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    with db_session_mod.SessionLocal() as db:
        stale = jobsvc.reset_stale_jobs(db)
        seeded = seed_work_dirs_from_env(db, settings)
        if stale or seeded:
            log.info("startup: stale jobs reset=%s, workdirs seeded=%s", stale, seeded)
    pipeline.register_all()
    jobsvc.start_worker()
    yield


app = FastAPI(title="Sophos", version=APP_VERSION, lifespan=lifespan)

app.add_middleware(CORSMiddleware, allow_origins=["*"],
                   allow_methods=["*"], allow_headers=["*"])


@app.exception_handler(HTTPException)
async def http_exception_handler(_: Request, exc: HTTPException) -> JSONResponse:
    """统一错误体为 {code, message}（docs/API_DESIGN.md §1/§4）。"""
    if isinstance(exc.detail, dict):
        return JSONResponse(status_code=exc.status_code, content=exc.detail)
    return JSONResponse(status_code=exc.status_code,
                        content={"code": "ERROR", "message": str(exc.detail)})


for _router in (health.router, workdirs.router, scan.router, process.router,
                jobs_api.router, videos.router, faces.router, ratings.router,
                train.router):
    app.include_router(_router, prefix="/api")

thumbs_dir = Path(settings.data_dir) / "thumbs"
thumbs_dir.mkdir(parents=True, exist_ok=True)
app.mount("/api/thumbs", StaticFiles(directory=str(thumbs_dir), check_dir=True), name="thumbs")

# frontend 构建产物托管（M5）；dist 不存在时跳过（纯后端模式）
_dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if _dist.is_dir():
    app.mount("/", StaticFiles(directory=str(_dist), html=True), name="frontend")
else:
    log.info("frontend dist not found (%s); API-only mode", _dist)
