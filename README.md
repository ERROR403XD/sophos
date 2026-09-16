# Sophos — 视频面容评分系统

基于**本地视频库**的女性面容识别与个性化颜值评分系统：

> 扫描工作目录中的视频 → 抽取女性人脸形成面容库 → 基础模型打分 → 用户在 WebUI 上评分（1-10 打分 / 好评·差评 / 两两对比）→ 接续训练出"带用户倾向"的打分器 → 生成滚动更新的**视频-分数对照表**，并支持在线观看视频。

> **当前状态**：M1（文档与工程骨架）已完成（2026-09-16）。目前仅有文档与目录骨架，功能代码按批次逐步开发。
> 接手开发前请务必先读 [docs/HANDOFF.md](docs/HANDOFF.md) 与 [docs/DEVELOPMENT_PLAN.md](docs/DEVELOPMENT_PLAN.md)。

## 功能特性

- 📁 **多工作目录扫描**：支持配置一个或多个视频目录，增量扫描，只维护视频路径（不复制、不移动文件）
- 👩 **女性面容库**：人脸检测 → 性别过滤（仅保留女性）→ 质量过滤 → 特征提取 → 同视频内聚类，一个视频可形成多张明显区别的面容
- 🎯 **基础打分**：基于 SCUT-FBP5500 系颜值回归模型，ONNX 统一推理（检测用 SCRFD/MTCNN，特征用 MobileFaceNet）
- 🖱️ **用户评分**：WebUI 提供三种评分方式——1-10 打分、好评/差评、两两对比
- ⚖️ **对比评分**：两个面容 A/B 并排，选更好的一张；偏好信号不受"分数尺标"漂移影响，独立入库存证
- 🧠 **接续训练**：基于用户评分训练个性化打分器，滚动更新各面容与视频的个性化分数
- 📊 **视频-分数对照表**：存于 SQLite，滚动更新，WebUI 中可排序/筛选/搜索查看
- ▶️ **在线观看**：HTTP Range 流式播放本地视频
- 🐳 **Docker 部署**（规划于 M7）：单容器一键启动

## 架构总览

```
┌──────────────────────────────────────────────────────────────────────┐
│                        工作目录（可配置多个）                          │
│            E:\videos    F:\clips    /media/videos ...                │
└──────────────────────────────┬───────────────────────────────────────┘
                               │ ① 增量扫描 scanner（只记路径）
                               ▼
                        video 表 (pending)
                               │ ② 抽帧 frame_sampler (ffmpeg)
                               ▼
   face_engine：③ 人脸检测(SCRFD/MTCNN) → 性别过滤(仅女性)
               → 质量过滤(尺寸/清晰度) → 特征 embedding(MobileFaceNet)
                               │
                               ▼ ④ 视频内聚类 clustering
                    face_identity（面容库，一视频多面容）
                               │
              ┌────────────────┼─────────────────────┐
              ▼                ▼                     ▼
        缩略图入库        ⑤ 基础打分 scorer        ⑦ 用户评分 user_rating
                       (SCUT-FBP5500)          (1-10 / 好评·差评, WebUI)
                               │                     │
                               │                     ▼
                               │            ⑧ 接续训练 personalizer
                               │            (个性化打分器, 版本化)
                               ▼                     │
                        ⑥ aggregator 聚合 ◄──────────┘
                       video_score（滚动更新）
                               │
                               ▼
        WebUI：视频-分数对照表 + 在线观看(Range 流式) + 评分页 + 任务页
```

## 技术栈

| 层 | 选型 | 说明 |
|---|---|---|
| 后端 | Python 3.10+ · FastAPI · Uvicorn | 单进程 + 后台 worker 线程，无需消息队列 |
| 数据库 | SQLite + SQLAlchemy 2.0 | 单机零运维，预留迁移 PostgreSQL 的可能 |
| 推理 | ONNX Runtime（CPU 优先，预留 GPU） | 所有视觉模型统一 ONNX 格式 |
| 视觉模型 | SCRFD（或 MTCNN 备选）· genderage · MobileFaceNet · SCUT-FBP5500 系 | 详见 `docs/DECISIONS.md` ADR-004~006 |
| 视频处理 | ffmpeg | 抽帧；容器镜像内置 |
| 前端 | Vue 3 + Vite + Element Plus | 构建产物由 FastAPI 静态托管（单容器） |
| 个性化训练 | scikit-learn（Ridge/MLP，先轻量方案） | 后续可选 PyTorch 微调 |
| 部署 | Docker / docker compose | M7 落地 |

## 目录结构

```
X:\Sophos\
├── README.md                 ← 本文件
├── docs\
│   ├── ARCHITECTURE.md       ← 架构与模块设计（必读）
│   ├── DATA_MODEL.md         ← 数据库表结构与状态机（必读）
│   ├── API_DESIGN.md         ← REST API 设计
│   ├── DEVELOPMENT_PLAN.md   ← 分批次开发计划 + 进度表（必读）
│   ├── HANDOFF.md            ← 交接文档（每批次结束必须更新）
│   └── DECISIONS.md          ← 技术决策记录（ADR）
├── backend\                  ← FastAPI 后端（M2 起实现）
│   ├── app\main.py · config.py
│   ├── app\api\              ← 路由层
│   ├── app\db\               ← SQLAlchemy 模型与会话
│   ├── app\services\         ← 核心业务：scanner / face_engine / scorer / personalizer ...
│   └── tests\                ← pytest
├── frontend\                 ← Vue3 WebUI（M5 起实现）
├── docker\                   ← Dockerfile / compose（M7 落地）
├── scripts\                  ← 模型下载、备份等辅助脚本
└── data\                     ← 运行时数据（git 忽略）：db / thumbs / models / logs
    └── models\               ← ONNX 模型文件放置处（见其中 README）
```

## 开发批次与当前进度（速览）

| 批次 | 内容 | 状态 |
|---|---|---|
| M1 | 文档、目录骨架、README、进度表 | ✅ 完成（2026-09-16） |
| M2 | 后端核心骨架：配置/DB/视频扫描/视频表/在线播放 | ✅ 完成（2026-09-16） |
| M3 | 人脸引擎：抽帧/检测/性别/特征/聚类/面容库 | ✅ 完成（2026-09-16） |
| M4 | 基础打分 + 视频综合分（滚动更新） | ✅ 完成（2026-09-16） |
| M5 | WebUI 第一版（评分页/对比/视频表/播放/任务页） | ✅ 完成（2026-09-16） |
| M6 | 用户偏好接续训练 | ✅ 完成（2026-09-16） |
| M7 | Docker 部署与端到端收尾 | ⬜ 未开始 |

详细任务清单、验收标准与风险见 **[docs/DEVELOPMENT_PLAN.md](docs/DEVELOPMENT_PLAN.md)**。

## 快速开始

### Docker 一键部署（推荐，见 [docker/README.md](docker/README.md)）

```cmd
cd /d X:\Sophos
copy .env.example .env        :: 编辑 .env 设置宿主视频目录 SOPHOS_VIDEOS_HOST
docker compose up -d --build
docker compose run --rm sophos python scripts/download_models.py   :: 首次拉模型
:: 打开 http://localhost:8000
```

### 开发模式

```cmd
cd /d X:\Sophos\backend
.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000
:: 打开浏览器访问 http://127.0.0.1:8000/ 即是 WebUI
:: API 文档: http://127.0.0.1:8000/docs    测试: .venv\Scripts\python.exe -m pytest
```

WebUI 五个页签：**评分**（1-10 + 👍👎，自动下一张）、**对比**（A/B 选更好一张）、**视频库**（分数表 + 在线播放）、**训练**（个性化打分器训练/启用/回退）、**任务与设置**（目录管理 + 扫描/处理）。前端开发模式：`cd frontend && set PATH=X:\Sophos\tools\node-v22.23.2-win-x64;%PATH% && npm run dev`（需先 `npm install`）。

本机开发已预置：ffmpeg（`tools/ffmpeg-*/bin`，自动定位）、模型四件套（`data/models/`）、node 便携版、MinGit（`tools/cmd/git.exe`）。

## 文档索引

| 文档 | 用途 |
|---|---|
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | 模块划分、数据流、关键设计（幂等/滚动更新/流式播放/训练闭环） |
| [DATA_MODEL.md](docs/DATA_MODEL.md) | 全部表结构、索引、状态机、保留与清理策略 |
| [API_DESIGN.md](docs/API_DESIGN.md) | API 约定与逐端点定义 |
| [DEVELOPMENT_PLAN.md](docs/DEVELOPMENT_PLAN.md) | 批次划分、任务清单、验收标准、风险表 |
| [HANDOFF.md](docs/HANDOFF.md) | **每批次交接必读必写**：当前状态、下一步入口 |
| [DECISIONS.md](docs/DECISIONS.md) | 已定/待定的技术决策及理由 |

## 合规与隐私

- 所有视频与人脸数据**仅在本地处理**，不向任何外部服务上传。
- 所用开源模型多为**研究用途许可**（如 InsightFace 系列为非商业许可），本项目定位为个人本地工具，请勿用于商业用途。
