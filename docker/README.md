# Docker 部署（M7 落地）

规划（docs/ARCHITECTURE.md §4）：单容器 `sophos`，内含 FastAPI + 前端静态产物 + ffmpeg + onnxruntime。

## 规划中的 compose 结构

```yaml
services:
  sophos:
    build: ..
    ports: ["8000:8000"]
    volumes:
      - /path/to/videos:/videos:ro     # 工作目录（只读，路径可多个）
      - ./data:/app/data               # db / models / thumbs / logs
    environment:
      SOPHOS_WORK_DIRS: '["/videos"]'  # 首次初始化默认值
```

## 落地清单（M7）

- [ ] `Dockerfile`：python 基础镜像 + ffmpeg；多阶段构建（node 构建 frontend/dist）；模型层利用 BuildKit 缓存
- [ ] `docker-compose.yml` + `.env.example`
- [ ] 首次启动引导：模型下载脚本（`scripts/download_models.py`）、工作目录配置
- [ ] Windows 宿主注意：容器内路径需与 DB 中 `video.path` 一致（路径映射测试）
- [ ] 端到端验收：`docker compose up -d` 后完成 M5 全流程
