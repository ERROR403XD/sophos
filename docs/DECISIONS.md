# 技术决策记录（DECISIONS / ADR）

> 记录"为什么这么选"。状态：**已定** / **待定**（待定项需在标注批次前定稿并回写本文）。

| # | 决策 | 状态 | 结论 |
|---|---|---|---|
| 001 | 后端语言与框架 | 已定 | Python 3.10+ / FastAPI（onnxruntime·opencv·ffmpeg 生态友好，自动 API 文档） |
| 002 | 数据库 | 已定 | SQLite + SQLAlchemy 2.0（单机单用户零运维；face 级数据预计 <10⁵ 行足够；预留迁 PG） |
| 003 | 推理运行时 | 已定 | ONNX Runtime，CPU 优先；模型统一 ONNX 格式，provider 可配预留 GPU |
| 004 | 人脸检测器 | 已定 | 首选 SCRFD（`det_10g.onnx`，insightface buffalo_l，快且准）；**MTCNN 作为可切换备选**（需求点名，接口保留） |
| 005 | 性别与特征模型 | 已定 | genderage.onnx（性别/年龄）过滤女性；MobileFaceNet（ArcFace w600k_mbf）512 维 embedding；5 点对齐 112×112 |
| 006 | 颜值基线模型 | **已定（M4 落地）** | SCUT-FBP5500 预训练 ResNet-18 回归：HF `Gustrd/SCUT-FBP5500-PyTorch-Model`（MIT；源为 Torch7 Caffe 转换权重，键名 group1/group2.fullyconnected 需映射到 torchvision 结构）→ `beauty_scut.onnx`；raw 1-5 分映射 0-100；输入=bbox 外扩 25% 裁剪（非 arcface 对齐图，训练集是整张正脸照）。etrain 源（Google Drive）已失效弃用 |
| 007 | 人脸聚类 | 已定（MVP） | 视频内余弦阈值聚类（agglomerative/Chinese Whispers），阈值默认 0.68 可配；跨视频合并列为扩展 |
| 008 | 个性化训练方案 | **已定（M6 落地）** | numpy 手写**联合线性打分头**（score(x)=w·x+b，全批 GD）：绝对评分 MSE（score→(v-1)/9·100；**up→100/down→10**）+ pairwise softplus（RankNet/BT 式）+ L2，共用打分头；门槛总样本≥20；版本 v{n}.npz+meta.json；启用是显式动作。原 sklearn Ridge/MLP 计划作废（pairwise 联合需自定义损失；零依赖收益）；非线性/GPU 微调列为后续可选 |
| 009 | 前端 | 已定 | Vue3 + Vite + Element Plus；构建产物由 FastAPI 静态托管（单容器部署） |
| 010 | 视频播放 | 已定（MVP） | HTTP Range 直读源文件（mp4/webm/m4v/h264-mov）；不支持的格式 UI 标记；ffmpeg 转码 M7 评估 |
| 011 | 任务模型 | 已定（MVP） | 进程内单 worker 线程 + job 表（断点续跑）；不引入 celery/redis |
| 012 | 模型文件分发 | **已定（M3/M4 实测）** | `scripts/download_models.py`（curl 优先，支持 `--zip` 本地包与 `--pkg buffalo_l`）；beauty 模型由 `convert_beauty_model.py` 从 HF 权重导出（需临时装 torch，运行时不依赖）；HF/GitHub 直链在本机网络可用，Google Drive 不可用 |
| 013 | 对比评分（两两比较） | 已定（2026-09-16 用户新增需求） | 第三种评分方式：A/B 面容选更好一张，存 `pair_comparison`（DATA_MODEL §2.9）；训练时与绝对评分共用打分头，pair 走 pairwise logistic（RankNet/Bradley-Terry 式）联合损失；不维护 Elo 双分数体系，训练前 UI 排序仍用 base_score；选对策略默认"base_score 差 ≤10 的未对比对优先" |
| 014 | 面容准入（R1，P1/P2） | **已定（R1 落地）** | **先聚类、identity 级裁决**替代样本级性别过滤（根因：genderage 在模糊/侧脸上波动大，单帧即成 identity 造成男性假阳性）：全部候选样本 embed → Chinese Whispers → 组内 female_prob 均值 ≥0.60 保留（单样本 identity 用更严的 0.65 写死）。样本级门控管"能不能作证据"：尺寸(64px)/**截断**(出画>20%边长剔除)/**质量门**(≥0.15 真实生效)/**姿态**(5 点启发式 yaw>80°/pitch>40° 剔除，只剔极端；定标 scripts/probe_pose.py)。遮挡三规则：库内保留可评分；mean_embedding 只用干净样本(occlusion_score<0.6)；全遮挡 identity 置空 embedding 剔出训练集。合并 pass(≥0.78)+top-N(16) 修剪解决同人碎裂（P3） |
| 015 | 播放三档（R1，P4） | **已定（R1 落地）** | 按**编码能力**分档替代扩展名一刀切：扫描期 ffprobe 探测 vcodec/acodec 入库（失败播放期再试）。①direct：mp4/m4v/webm/mov 且 h264/vp9+aac/opus（探测失败乐观直出，保持 M2 行为）；②remux：容器不兼容但 h264+aac → `ffmpeg -c copy` fMP4 管道（秒开 CPU≈0；-map 0:v:0 -map 0:a:0? 防字幕轨 mux 失败）；③transcode：其余 → libx264 veryfast crf23+aac fMP4 管道。②③走 StreamingResponse，客户端断开 kill 子进程，Semaphore 限流(默认 1)；`SOPHOS_TRANSCODE_ENABLED=false` 回退 415；响应头 `X-Sophos-Stream-Mode` 供前端提示。转码缓存列为后续可选 |
| 016 | 面容准入 R2 强化（用户验收反馈：男性高置信误判 + 侧脸/小脸/不完整漏网） | **已定（R2 落地）** | ①**性别双模型一致同意**：genderage 在部分男性脸上高置信误判（E01 实测 fp 0.83–1.00），单模型投票无法纠正 → 引入 CLIP ViT-B/32 零样本第二意见（`scripts/export_clip_gender.py` 导出视觉塔 ONNX+固化 prompt 向量），identity 级两票须同时过阈（E01 审计：4 男性 CLIP≤0.07 / 13 女性 ≥0.63，完美分离）。②**姿态换真模型**：5 点启发式对近全侧脸低估 ~30°（真 ~70° 估成 near≤45）→ 引入 6DRepNet 系 ResNet-18 头部姿态 ONNX（GitHub yakhyo/head-pose-estimation，MIT），样本门与 rep 侧脸拒绝（`allow_side_rep=false`，yaw>45 不入评分库）均用模型值，缺文件回退启发式。③**实测不可行项**：CLIP 零样本 profile/occluded 在紧脸裁剪上区分度差/误报高（正面脸 profile 0.8+、lena 帽子 occluded 0.795），只作记录不裁决。④min_face 64→80、kps 出画剔除 |
| 017 | 缩略图人像取景 + 质量门 v3（R3，用户反馈：截图范围太小、暗脸/糊脸仍多，宁缺毋滥） | **已定（R3 落地）** | ①**缩略图改人像取景**：bbox 外扩 头顶+20%/两侧各+20%/向下+80%（`face_engine.portrait_crop`，高度 320 原生分辨率、JPEG q90），替代 112 对齐脸放大——观感清晰度大幅提升；特征/打分/CLIP 输入**不变**（识别口径与校准不受影响）。抽帧保留至入库后（finally 清理）。②**质量分 v3**：sharp 归一 **/200→/80 重新定标**（旧归一把正常视频脸全压在 0.15-0.3 无法与糊脸区分；E01 定标：正常脸 lap≈32-57→0.4-0.7，糊脸 <20→<0.25）+ **曝光因子**（亮度<30 线性衰减到 0）+ **对比度因子**（std<12 衰减到 0），`min_quality` 0.15→0.30。三因子须同时达标=治暗脸/糊脸且不误杀正常暗场景脸（E01 已认可脸实测 0.30-0.71 全过）。首版乘性方案（曲线过陡+阈值 0.25）曾把 7 张已认可脸全杀，据成分探针回退重设计 |
| 018 | 视频内双层 merge + 同帧共现否决（R4，PLAN_v1.0.4 §2-§6） | **已定（R4 落地）** | 碎裂基线（T1，主库 E01-E16）：321 identity 中 **~78% 单样本**（E14：37 中 26），merge pass 需强化但不重写聚类。双层判定：①高置信 组间全样本均值余弦 ≥0.78 直接合并（沿 R1）；②谨慎层 [0.72, 0.78) 须同时满足 双方 ≥2 干净样本 + 干净样本均值也过线 + **无同帧共现**（face.timestamp_sec 差 ≤0.5s → 一票否决，优先级高于任何 embedding 相似度——同框必为两人）。原则：宁可留少量重复 identity 不误合并不同人（Robin/Lily 不能合成一个）；性别一致性由上游裁决保证不再复查。阈值全配置化（MERGE_REVIEW_THRESHOLD / MERGE_COOCCUR_TOLERANCE_SEC） |
| 019 | diverse pair 策略：人物优先对比 + 不做跨视频合并（R4，PLAN_v1.0.4 §7-§19） | **已定（R4 落地）** | 对比优先级改为 **明显不同人物 > 不同视频 > 分差小 > 随机**（原 ADR-013 的"分差≤10 优先"降为层内次级条件）。"不同人物"= 不落库软信号 `different_person_confidence`：同帧共现 1.0 > mean_embedding 余弦 ≤0.40（明显不同）> 中间未知 > ≥0.60（很像，降级不禁止）。**不建立 global person / 不永久禁止跨视频同演员 pair**（候选不足时自然 fallback）；`pair_comparison` 表结构不变；similar 保留原语义仅轻度人物偏好；random 不变。前端默认 diverse |
| 020 | 在线播放 404 根因与 stream_url 契约（R4，PLAN_v1.0.4 §20-§25） | **已定（R4 落地）** | 根因定位：**前端 axios HEAD 探测双前缀**——`api.head('/api/videos/{id}/stream')` 经 `baseURL:'/api'` 实际请求 `/api/api/...` → 404 → 播放弹窗被误杀（"Request failed with status code 404"）。修复：①`GET /api/videos`（列表/详情）下发 `stream_url`（后端唯一真源），前端原生 `<video :src>` 播放、**删除 axios 探测**（媒体请求不得走 axios，保 Range/断连语义）；②404 分型 VIDEO_NOT_FOUND / SOURCE_NOT_FOUND；③remux/transcode **起播预检**：首块产出前失败 → 500 STREAM_FAILED / TRANSCODE_FAILED（stderr 尾部入 message+日志），中途失败记完整上下文（video_id/source/mode/cmd/return_code/stderr tail），ffmpeg 缺失 → FFMPEG_NOT_FOUND，不再伪装 404/415；④`/api/*` 先于 StaticFiles(html=True) 注册 + 回归测试 |

## 关键理由补充

- **ADR-004/005**：insightface 官方模型包（buffalo_l）单文件即可获得检测+性别+特征三件套，质量经过大规模验证；MTCNN（facenet-pytorch 导出 ONNX）作为对照以防 SCRFD 在特定素材上表现异常。
- **ADR-006**：SCUT-FBP5500 是最常用的公开颜值数据集（5500 人、5 分制、多人标注），训练回归头的成本低（MobileNet/ResNet backbone，CPU 可推理）；输出 1-5 分线性映射 0-100。
- **ADR-007**：需求是"一个视频可形成多张有明显区别的面容"，视频内聚类即可满足；跨视频同人合并引入身份漂移风险，列为扩展。
- **ADR-011**：预计单机使用，处理吞吐瓶颈在 ffmpeg 与 CPU 推理，单 worker 串行已足够，且显著降低断点续跑的复杂度。

## 许可与合规备忘

| 组件 | 许可要点 |
|---|---|
| insightface 模型（buffalo_l 等） | 非商业研究用途 |
| SCUT-FBP5500 数据集 | 学术研究用途 |
| 本项目产出 | 个人本地工具定位；处理全程不出本机 |
