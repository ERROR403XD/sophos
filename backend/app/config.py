"""应用配置（M2 实现）。

环境变量统一前缀 SOPHOS_，可用 backend/.env 文件加载（env_file 相对运行目录）。
取值依据见 docs/DATA_MODEL.md 与 docs/ARCHITECTURE.md。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SOPHOS_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # ---- 基础路径 ----
    data_dir: Path = Path("./data")          # db/thumbs/models/logs 根目录
    db_path: Path | None = None              # 缺省 -> {data_dir}/sophos.db

    # ---- 工作目录初始值：JSON 数组字符串或 os.pathsep(Windows 为 ;) 分隔 ----
    # 仅用于 kv_setting.work_dirs 首次播种；之后以 WebUI/API 配置为准
    work_dirs: str = ""

    # ---- 视频处理（M3 消费） ----
    sample_interval_sec: float = 2.0         # 抽帧间隔
    min_face_size: int = 64                  # 最小人脸边长 px
    female_threshold: float = 0.5            # 女性判定阈值
    cluster_threshold: float = 0.68          # 视频内聚类余弦阈值
    det_threshold: float = 0.5               # 人脸检测置信度阈值

    # ---- 模型文件（models_dir 缺省 = data_dir/models；测试可指向真实模型目录）----
    models_dir: Path | None = None
    model_det: str = "det_500m.onnx"         # SCRFD；可选 det_10g.onnx（更准）
    model_emb: str = "w600k_mbf.onnx"        # MobileFaceNet 512d
    model_gender: str = "genderage.onnx"     # gender 0=女 1=男

    # ---- ffmpeg（空 = 自动定位：PATH > tools/ffmpeg*/bin）----
    ffmpeg_exe: str = ""

    def final_models_dir(self) -> Path:
        return self.models_dir if self.models_dir is not None else self.data_dir / "models"

    # ---- 聚合/训练 ----
    topk: int = 3                            # 视频综合分取 top-K 面容
    auto_train_every: int = 30               # 自动训练触发的新增评分条数

    # ---- 任务 ----
    job_wait_timeout_sec: float = 3600.0     # 单任务兜底超时（暂未启用，M3 复核）

    def final_db_path(self) -> Path:
        return self.db_path if self.db_path is not None else self.data_dir / "sophos.db"

    def parse_work_dirs(self) -> list[str]:
        raw = self.work_dirs.strip()
        if not raw:
            return []
        if raw.startswith("["):
            try:
                return [str(p) for p in json.loads(raw)]
            except json.JSONDecodeError:
                pass
        return [p for p in (s.strip() for s in raw.split(os.pathsep)) if p]


settings = Settings()
