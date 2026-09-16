# API 设计（API_DESIGN）

> 后端统一前缀 `/api`；交互式文档 `http://127.0.0.1:8000/docs`（FastAPI 自动生成）。
> "实现批次"标注各端点落地时间；本文为**设计稿**，实现时如需偏离，须回写本文并在 HANDOFF.md 记录。

## 1. 通用约定

- 响应均为 JSON；时间 ISO8601 UTC。
- 分页：`?page=1&page_size=50`（page_size 上限 200），返回：
  ```json
  { "items": [...], "total": 123, "page": 1, "page_size": 50 }
  ```
- 错误体：`{ "code": "NOT_FOUND", "message": "video 12 not found" }`，HTTP 状态码语义化（400/404/409/500）。
- 排序参数 `sort=final_score&order=desc`；搜索 `q=关键词`（对 filename）。

## 2. 端点总览

| 方法 | 路径 | 说明 | 批次 |
|---|---|---|---|
| GET | `/api/health` | 健康检查 + 版本 + db/worker 状态 | M2 |
| GET / POST / DELETE | `/api/workdirs` | 工作目录列表 / 新增 / 删除（存 kv_setting） | M2 |
| POST | `/api/scan/start` | 触发增量扫描，返回 job | M2 |
| POST | `/api/process/start` | 触发 pending 视频的人脸流水线，返回 job | M3 |
| GET | `/api/jobs`、`/api/jobs/{id}` | 任务列表（`?active=1`）/ 详情与进度 | M2 |
| GET | `/api/videos` | **视频-分数对照表**（分页/排序/搜索/筛选） | M2(M4 完善) |
| GET | `/api/videos/{id}` | 视频详情（含分数与面容摘要） | M2 |
| GET | `/api/videos/{id}/stream` | Range 流式播放（直接读源路径） | M2 |
| GET | `/api/faces` | 面容库列表（`?video_id=`、`?unrated=1` 优先未评） | M3 |
| GET | `/api/faces/{id}` | 面容详情（代表图/分数/样本数/时间点） | M3 |
| GET | `/api/thumbs/{identity_id}.jpg` | 面容缩略图（静态文件） | M3 |
| GET | `/api/faces/pair` | 抽一对面容供对比（`?strategy=similar\|random`） | M5 |
| POST | `/api/faces/pair/compare` | 记录对比结果 `{winner_id, loser_id}` | M5 |
| POST | `/api/faces/{id}/rating` | 提交评分 `{type, value}` | M5 |
| GET | `/api/ratings/stats` | 评分统计（总数/分布/两种方式各自数量） | M5 |
| POST | `/api/train/start` | 触发接续训练，返回 job | M6 |
| GET | `/api/train/status`、`/api/train/versions` | 当前训练状态 / 历史版本与指标 | M6 |
| POST | `/api/train/activate/{version}` | 启用某个性化模型版本（启用后触发重算） | M6 |

## 3. 关键端点定义

### 3.1 工作目录

```http
GET /api/workdirs
→ { "workdirs": ["E:\\videos", "F:\\clips"] }

POST /api/workdirs
{ "path": "E:\\videos" }
→ 201 { "path": "E:\\videos" }          # 存在性校验：目录必须存在

DELETE /api/workdirs?path=E:\videos
→ 200 { "ok": true, "workdirs": [...] }
```

### 3.2 扫描与处理任务

```http
POST /api/scan/start
→ 202 { "job": { "id": 7, "type": "scan", "status": "queued" } }

GET /api/jobs/{id}
→ { "id": 7, "type": "scan", "status": "done", "done": 1, "total": 1,
    "result": {"added": 12, "changed": 0, "missing": 0, "unchanged": 118},
    "error": null }
```

`process`（M3）为完整流水线：抽帧 → 检测/性别/特征 → 聚类 → 缩略图 →（M4）打分 → 聚合。

### 3.3 视频-分数对照表

```http
GET /api/videos?sort=final_score&order=desc&page=1&page_size=50&status=done
GET /api/videos?library=E:%5Cvideos          # R1(P5)：按库（dir_path 精确匹配）筛选，可与 q/status 叠加
→ {
  "items": [
    {
      "id": 3,
      "path": "E:\\videos\\a.mp4",
      "dir_path": "E:\\videos",
      "filename": "a.mp4",
      "duration_sec": 305.2,
      "identity_count": 4,
      "stream_mode": "direct",               # R1(P4)：direct|remux|transcode|unsupported
      "final_score": 86.5,
      "base_final": 83.1,
      "personalized_final": 86.5,
      "status": "done",
      "updated_at": "2026-09-20T08:00:00Z"
    }
  ],
  "total": 120, "page": 1, "page_size": 50
}

GET /api/videos/libraries                     # R1(P5)：库下拉选项 = DB 内 distinct dir_path
→ { "libraries": ["E:\\videos", "F:\\movies"] }
```

### 3.4 在线播放（R1 三档，ADR-015）

```http
GET /api/videos/3/stream
→ 响应头 X-Sophos-Stream-Mode: direct | remux | transcode
```

| 档位 | 条件 | 实现 |
|---|---|---|
| direct | mp4/m4v/webm/mov 且 h264/vp9 + aac/opus（探测失败时乐观直出） | FileResponse，真 Range 206 可拖动 |
| remux | 容器不兼容（mkv/avi/ts…）但 h264 + aac/无音轨 | `ffmpeg -c copy` → fMP4 流（200，无 Range） |
| transcode | 其余编码（hevc/mpeg4/…） | libx264 veryfast → fMP4 流（首次加载稍慢） |

- 不支持的格式/探测失败且不在白名单 → 415 + JSON 说明（注明探测失败或编码不支持）。
- remux/transcode 为 fMP4 分段流，浏览器自行 seek；转码受 `SOPHOS_TRANSCODE_MAX_CONCURRENCY` 限流，`SOPHOS_TRANSCODE_ENABLED=false` 时回退 415。

### 3.5 面容库与评分

```http
GET /api/faces?unrated=1&page=1&page_size=20
→ { "items": [
     { "id": 55, "video_id": 3, "rep_thumb": "/api/thumbs/55.jpg",
       "base_score": 78.4, "personalized_score": 81.0,
       "n_samples": 6, "timestamp_sec": 42.5,
       "female_prob_mean": 0.91,             # R1(P1)：identity 级性别置信度
       "occluded": false,                    # R1(P2)：遮挡标记（auto/manual）
       "my_rating": null }
   ], "total": 310, ... }

POST /api/faces/55/rating
{ "type": "score", "value": 8 }        # 或 { "type": "thumbs", "value": "up" }
→ 200 { "ok": true }

POST /api/faces/55/occlusion          # R1(P2)：人工遮挡标记（manual 覆盖 auto）
{ "occluded": true }
→ 200 { "ok": true, "occluded": true }

GET /api/ratings/stats
→ { "score_count": 120, "thumbs_count": 45, "pair_count": 210,
    "score_histogram": {"1":0,"2":1,...,"10":9},
    "unique_faces_rated": 103 }
```

### 3.6 两两对比（pairwise，ADR-013）

```http
GET /api/faces/pair?strategy=similar
→ { "a": {"id": 55, "rep_thumb": "/api/thumbs/55.jpg", "base_score": 78.4},
    "b": {"id": 82, "rep_thumb": "/api/thumbs/82.jpg", "base_score": 76.9} }
    # strategy=similar: 优先 base_score 接近（差 ≤10）且未对比过的对；random: 纯随机

POST /api/faces/pair/compare
{ "winner_id": 55, "loser_id": 82 }
→ 200 { "ok": true }
```

### 3.7 训练（M6）

```http
POST /api/train/start
→ 202 { "job": { "id": 9, "type": "train", "status": "queued" } }

GET /api/train/versions
→ { "versions": [
     { "version": "v3", "n_samples": 210, "mae": 6.2, "r2": 0.71,
       "active": true, "created_at": "..." }
   ] }
```

## 4. 错误码表

| code | HTTP | 场景 |
|---|---|---|
| DIR_NOT_FOUND | 400 | 工作目录不存在 |
| INVALID_RATING | 400 | 评分类型/取值非法 |
| NOT_FOUND | 404 | 资源不存在 |
| JOB_RUNNING | 409 | 同类任务已在运行 |
| FORMAT_UNSUPPORTED | 415 | 视频格式不支持在线播放 |
| NOT_ENOUGH_SAMPLES | 409 | 训练样本不足（默认 <20） |
| INTERNAL | 500 | 未分类错误 |
