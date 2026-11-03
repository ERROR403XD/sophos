"""用户偏好接续训练（M6 实现）。

设计（docs/ARCHITECTURE.md §3.6/§3.7、ADR-008/013）：
- 训练单元：identity 级。特征 x = [mean_embedding(512), base_score/100, rep_quality]。
- 标签：
  - 绝对评分（score 1-10 → (v-1)/9*100；thumbs up→100 / down→10，ADR-008 定稿）；
    同一 identity 取**最新一条**评分（跨 type）。
  - 两两对比（winner/loser），y=±1（ADR-013）。
- 模型：**线性打分头 z(x)=w·x+b**，联合损失 =
    w_abs·MSE(绝对样本) + w_pair·softplus(-y·(s_i-s_j)) + λ‖w‖²
  （pairwise logistic 即 RankNet/Bradley-Terry 式；与绝对评分**共用同一打分头**）。
  全批梯度下降（numpy），样本量小（几十~几千）CPU 秒级。
- **分数去饱和（R14/ADR-035；R14.2 定稿为百分位映射）**：pairwise 无界拉开 +
  512 维 embedding 对未评分人脸的外推，使原始 z 可达 ±数百（实测 ||w||≈20 时
  raw∈[-840,-41]）——任何固定尺度的有界映射都只能把并列点挪个位置
  （clip(0,100) → 大片 0/100；软饱和 tanh((z-50)/50) → 大片 99.99，用户复测证实）。
  定稿方案 = apply 时对全库 raw 做**排名百分位**映射：score = 0.01 + rank/(n-1)·99.98
  （4 位小数）——分布无关、保序、铺满整个区间，从数学上排除"大片并列"；
  语义变为"库内偏好百分位"（越高 = 越合口味），随库规模滚动变化属预期。
  曾试验 ①tanh 有界训练头（ds/dz≤50 放大梯度，第一步即饱和冻结，否决）
  ②软饱和 squash（并列点位移，治标，否决）；训练端保持原线性头。
  说明：开发计划原定 sklearn Ridge/MLP，因 pairwise 联合训练需自定义损失，
  改为 numpy 手写头（零新增依赖）；非线性模型列为后续可选。
- 版本化：data/models/personalizer/v{n}.npz（w/b/x_mean/x_std）+ v{n}.meta.json
  （n_abs/n_pair/mae/pair_acc/created_at）。
- 发布门槛：总样本（绝对+对比）≥ MIN_TOTAL_SAMPLES(20) 才允许训练；
  指标仅供人工判断，启用（activate）是显式动作。
- 启用：构建固定模型与输入快照，发布事务同时更新模型、分数与 score run 指针；
  任务入口要求同哈希且可验证训练隔离的有效 E0 评估。deactivate 回退基础分。
- 导入/导出（R11）：单个版本导出为一个 zip（{version}.npz + meta.json，几 KB，
  只含用户偏好本体，不含评分记录/面容库/DB）；导入校验后落盘为新版本，
  启用仍是显式动作（与训练后语义一致）。
"""
from __future__ import annotations

import io
import hashlib
import json
import math
import re
import time
import zipfile
from pathlib import Path

import numpy as np
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db.models import (
    AnalysisFace,
    Face,
    FaceIdentity,
    FaceScore,
    KVSetting,
    PairComparison,
    BlindAnnotationPair,
    UserRating,
)
from app.services import aggregator, scoring_inputs
from app.services import score_runs

ACTIVE_KEY = "active_pers_model"
MIN_TOTAL_SAMPLES = 20
# R14/ADR-035：LR 0.05→0.01 + 梯度范数裁剪。0.05 在小型库上会振荡发散
# （resid 50→253→1080→…，真实库 v1 的 mae=NaN 即此因；大库碰巧收敛）；
# 裁剪保证任何数据下步长有界。ITERS 1500→3000 补偿步长变小（仍秒级）。
LR = 0.01
ITERS = 3000
L2 = 1e-4
GRAD_CLIP_NORM = 2.0

# 特征布局 [embedding(512), base/100, rep_quality] 的总维度。导入包校验用：
# 维度不符 = 导出方与本实例的特征定义不同（跨大版本），启用必然写坏分，
# 必须在导入时就拒绝（训练特征布局变更时须同步改这里并考虑旧包兼容）。
FEATURE_DIM = 514
FEATURE_SCHEMA_ID = "embedding512-base100-quality-v1"
EXPECTED_LABEL_SCHEMA = "score-only-v2"

# 版本号口径：v{正整数}。所有以 version 拼接文件名的入口都先过此校验（防穿越），
# _load 在 activate 链路上，export/import 独立校验。
_VERSION_RE = re.compile(r"v\d+\Z")
_IMPORT_MAX_BYTES = 64 * 1024 * 1024  # 导入包防呆上限（真实模型 npz ≈ 8KB）


class NotEnoughSamples(RuntimeError):
    pass


def dataset_id(session: Session) -> str:
    """稳定数据集标识，导入其他库的模型不得仅按数字 ID 证明隔离。"""
    import uuid
    from sqlalchemy.dialects.sqlite import insert
    key = "training_dataset_id"
    row = session.get(KVSetting, key)
    if row is None:
        session.execute(insert(KVSetting).values(key=key, value=json.dumps(str(uuid.uuid4())))
                        .on_conflict_do_nothing(index_elements=[KVSetting.key]))
        session.commit()
        row = session.get(KVSetting, key)
    return json.loads(row.value)


# ---------------- 训练数据构建 ----------------

def _rating_to_label(rating_type: str, value: str) -> float | None:
    if rating_type == "score":
        return (int(value) - 1) / 9.0 * 100.0
    # H03 过渡策略：thumbs 是喜欢/不喜欢门槛信号，不再是绝对 1-10 分。
    # 独立 thumbs 目标与多任务头在 H03 后续批次实现；本函数不得伪造绝对分。
    return None


def latest_rating_map(
        session: Session) -> dict[int, dict[str, tuple[int, int, str, str]]]:
    """identity -> 每个 rating_type 的最新事件（按 id 稳定选择）。"""
    rows = session.execute(
        select(UserRating.id, UserRating.identity_id, UserRating.rating_type,
               UserRating.rating_value)
        .order_by(UserRating.id.asc())
    ).all()
    latest: dict[int, dict[str, tuple[int, int, str, str]]] = {}
    for rating_id, iid, rating_type, value in rows:
        latest.setdefault(iid, {})[rating_type] = (
            rating_id, iid, rating_type, value)
    return latest


def _recency_weights(record_ids: list[int]) -> np.ndarray:
    """按记录写入顺序线性加权，最新记录权重为最早记录的两倍。"""
    count = len(record_ids)
    if count <= 1:
        return np.ones(count, dtype=np.float32)
    return (1.0 + np.arange(count, dtype=np.float32) / (count - 1)).astype(
        np.float32)


def identity_features(session: Session, identity_ids: list[int] | None = None
                      ) -> dict[int, np.ndarray]:
    """identity -> 特征向量 [embedding(512), base/100, rep_quality]。

    R1(P2)：mean_embedding 为空的 identity（整组无干净样本，fully-occluded）
    不产出特征——既不进训练集，也不写个性化分（其评分仍计入统计与页面展示）。

    R5 大规模（ADR-024）：identity_ids 给定时只加载这些行——训练集是
    评分/对比过的 identity（用户生成，千级），绝不能为训练扫全库加载
    数十万条 512 维 embedding（≈GB 级 IO）；apply 场景则分块传入。
    """
    stmt = (select(FaceIdentity.id, FaceIdentity.mean_embedding,
                   FaceScore.base_score, Face.quality_score)
            .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id)
            .outerjoin(Face, Face.id == FaceIdentity.rep_face_id))
    if identity_ids is not None:
        if not identity_ids:
            return {}
        stmt = stmt.where(FaceIdentity.id.in_(identity_ids))
    feats: dict[int, np.ndarray] = {}
    for iid, emb, base_score, quality in session.execute(stmt).all():
        if emb is None:
            continue  # fully-occluded：无干净样本 embedding，剔除出个性化链路
        base = (base_score if base_score is not None else 50.0) / 100.0
        q = quality if quality is not None else 0.0
        feats[iid] = np.concatenate(
            [np.frombuffer(emb, dtype=np.float32),
             np.array([base, q], dtype=np.float32)])
    return feats


def _analysis_features(session: Session) -> dict[int, np.ndarray]:
    rows = session.execute(
        select(AnalysisFace.id, AnalysisFace.embedding, AnalysisFace.base_score,
               AnalysisFace.rep_quality)
    ).all()
    feats: dict[int, np.ndarray] = {}
    for face_id, emb, base_score, quality in rows:
        if emb is None:
            continue
        base = (base_score if base_score is not None else 50.0) / 100.0
        q = quality if quality is not None else 0.0
        feats[-face_id] = np.concatenate(
            [np.frombuffer(emb, dtype=np.float32),
             np.array([base, q], dtype=np.float32)])
    return feats


def _training_identity_ids(session: Session) -> list[int]:
    """参与训练的 identity 集 = 有评分的 ∪ 出现在对比中的（R5 大规模口径）。"""
    from app.services import preference_partitions
    preference_partitions.synchronize_training_boundary(session)
    excluded_videos = preference_partitions.excluded_video_ids(session)
    evaluation_ids = set(session.execute(
        select(BlindAnnotationPair.left_identity_id)
    ).scalars())
    evaluation_ids.update(session.execute(
        select(BlindAnnotationPair.right_identity_id)
    ).scalars())
    if excluded_videos:
        evaluation_ids.update(session.scalars(select(FaceIdentity.id).where(
            FaceIdentity.video_id.in_(excluded_videos))))
    rated = set(session.execute(select(UserRating.identity_id)).scalars())
    pairs = session.execute(
        select(PairComparison.winner_identity_id, PairComparison.loser_identity_id)).all()
    for w, l in pairs:
        rated.add(w)
        rated.add(l)
    return sorted(rated - evaluation_ids)


def build_training_set(session: Session) -> dict:
    """返回训练样本及按记录时间递增的权重（评分取最新一条）。"""
    feats = identity_features(session, _training_identity_ids(session))
    feats.update(_analysis_features(session))
    ratings = latest_rating_map(session)

    used_identity_ids = set()
    abs_samples = []
    rating_ids = []
    rated_events = sorted(
        (event for events in ratings.values() for event in events.values()),
        key=lambda event: event[0])
    for rating_id, iid, rating_type, value in rated_events:
        label = _rating_to_label(rating_type, value)
        if iid in feats and label is not None:
            used_identity_ids.add(iid)
            rating_ids.append(rating_id)
            abs_samples.append((feats[iid], label))

    pair_samples = []
    comparison_ids = []
    for comparison_id, w, l in session.execute(
            select(PairComparison.id, PairComparison.winner_identity_id,
                   PairComparison.loser_identity_id)
            .order_by(PairComparison.id.asc())).all():
        if w in feats and l in feats:
            used_identity_ids.update((w, l))
            comparison_ids.append(comparison_id)
            pair_samples.append((feats[w], feats[l], 1.0))

    return {
        "training_manifest": {
            "schema": "training-objects-v1", "dataset_id": dataset_id(session),
            "identity_ids": sorted(used_identity_ids),
            "rating_ids": rating_ids, "pair_ids": comparison_ids,
        },
        "abs": abs_samples,
        "pairs": pair_samples,
        "abs_weights": _recency_weights(rating_ids),
        "pair_weights": _recency_weights(comparison_ids),
    }


# ---------------- 训练 ----------------

def _standardize_params(pooled: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    mean = pooled.mean(axis=0)
    std = pooled.std(axis=0)
    return mean.astype(np.float32), np.maximum(std, 1e-6).astype(np.float32)


def _pair_acc(w, b, pairs):
    if not pairs:
        return None
    correct = 0
    for xi, xj, y in pairs:
        correct += 1 if ((w @ xi + b) - (w @ xj + b)) * y > 0 else 0
    return round(correct / len(pairs), 4)


def percentile_scores(raws: list[float] | np.ndarray) -> np.ndarray:
    """Map raw utilities to fixed-snapshot percentile display scores.

    Ties share the average rank; the single-object and all-tied cases are the
    median 50 rather than artificial 0/100 extremes.
    """
    raw = np.asarray(raws, dtype=np.float64)
    if raw.size == 0:
        return np.empty(0, dtype=np.float64)
    if raw.size == 1 or np.all(raw == raw[0]):
        return np.full(raw.size, 50.0, dtype=np.float64)
    order = np.argsort(raw, kind="stable")
    sorted_raw = raw[order]
    _, starts = np.unique(sorted_raw, return_index=True)
    ends = np.append(starts[1:], raw.size)
    sorted_ranks = np.repeat((starts + ends - 1) / 2.0, ends - starts)
    result = np.empty(raw.size, dtype=np.float64)
    result[order] = sorted_ranks
    return np.round(0.01 + (result / (raw.size - 1)) * 99.98, 4)


def train(session: Session, models_dir: Path) -> dict:
    """训练新版本并落盘；返回 meta dict（不自动启用）。"""
    data = build_training_set(session)
    session.commit()
    n_abs, n_pair = len(data["abs"]), len(data["pairs"])
    total = n_abs + n_pair
    if total < MIN_TOTAL_SAMPLES:
        raise NotEnoughSamples(
            f"not enough samples: {total} (abs={n_abs}, pair={n_pair}) "
            f"< {MIN_TOTAL_SAMPLES}; keep rating/comparing faces first")

    pooled = np.stack([x for x, _ in data["abs"]] +
                      [xi for xi, _, _ in data["pairs"]] +
                      [xj for _, xj, _ in data["pairs"]])
    x_mean, x_std = _standardize_params(pooled)

    def norm(x):
        # R14/ADR-035：标准化后按维裁剪 ±10。训练池某维近乎常数时 x_std 触底
        # 1e-6，库内其他人脸该维会被放大 ±1e6——一步梯度即数值发散（真实库
        # v1 的 mae=NaN 即此因），溢出后整库分数变 NaN。裁剪既稳住训练，
        # 也限制外推幅度（配合 apply 端软饱和）。
        return np.clip((x - x_mean) / x_std, -10.0, 10.0)

    dim = pooled.shape[1]
    rng = np.random.default_rng(42)
    w = rng.normal(0, 0.01, dim).astype(np.float32)
    b = 50.0

    abs_X = np.stack([norm(x) for x, _ in data["abs"]]) if n_abs else None
    abs_y = np.array([y for _, y in data["abs"]], dtype=np.float32) if n_abs else None
    abs_sw = np.asarray(data.get("abs_weights", np.ones(n_abs)), dtype=np.float32)
    pair_sw = np.asarray(data.get("pair_weights", np.ones(n_pair)), dtype=np.float32)
    abs_sum = float(abs_sw.sum()) if n_abs else 0.0
    pair_sum = float(pair_sw.sum()) if n_pair else 0.0
    weight_total = abs_sum + pair_sum
    w_abs = abs_sum / weight_total if abs_sum else 0.0
    w_pair = pair_sum / weight_total if pair_sum else 0.0

    # R5 大规模（ADR-024）：pair 梯度向量化——原逐对 Python 循环每轮重算
    # 归一化，千级 pair × 1500 轮是分钟级热点；预归一化 + 矩阵化后秒级。
    pair_D = pair_Y = None
    if n_pair:
        pair_D = np.stack(
            [norm(xi) - norm(xj) for xi, xj, _ in data["pairs"]]).astype(np.float32)
        pair_Y = np.array([y for _, _, y in data["pairs"]], dtype=np.float32)

    for _ in range(ITERS):
        grad_w = np.zeros(dim, dtype=np.float32) + L2 * w
        grad_b = 0.0
        if n_abs:
            resid = abs_X @ w + b - abs_y
            weighted_resid = abs_sw * resid
            grad_w += w_abs * (2.0 / abs_sum) * (abs_X.T @ weighted_resid)
            grad_b += w_abs * (2.0 / abs_sum) * float(weighted_resid.sum())
        if n_pair:
            grad_w += _pair_gradient(w, pair_D, pair_Y, pair_sw,
                                     weight=w_pair, total_weight=pair_sum)
        # R14：梯度范数裁剪（w/b 联合）——病态数据（小库/近常数维）下
        # MSE 梯度爆发会振荡发散，裁剪后步长恒有界，收敛性数据无关。
        gnorm = float(np.sqrt(np.float64(grad_w @ grad_w) + grad_b * grad_b))
        if gnorm > GRAD_CLIP_NORM:
            k = np.float32(GRAD_CLIP_NORM / gnorm)
            grad_w *= k
            grad_b *= k
        w -= LR * grad_w
        b -= LR * grad_b

    mae = r2 = None
    if n_abs:
        pred = abs_X @ w + b
        mae = round(float(np.abs(pred - abs_y).mean()), 2)
        ss_res = float(((pred - abs_y) ** 2).sum())
        ss_tot = float(((abs_y - abs_y.mean()) ** 2).sum())
        r2 = round(1 - ss_res / ss_tot, 4) if ss_tot > 1e-9 else None
    pair_acc = _pair_acc(w, b, [(norm(xi), norm(xj), y) for xi, xj, y in data["pairs"]])

    meta = {
        "n_abs": n_abs, "n_pair": n_pair,
        "mae_train": mae, "r2_train": r2, "pair_acc": pair_acc,
        "feature_dim": int(dim), "output": "linear",
        "feature_schema": FEATURE_SCHEMA_ID,
        "label_schema": EXPECTED_LABEL_SCHEMA,
        "training_cutoff_id": max(
            [row.id for row in session.query(UserRating)] +
            [row.id for row in session.query(PairComparison)], default=0),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    from app.services import model_files
    return model_files.write_version(models_dir, {
        "w": w, "b": np.float32(b), "x_mean": x_mean, "x_std": x_std,
        "training_manifest": json.dumps(data.get("training_manifest"))}, meta)


def _pair_gradient(w: np.ndarray, pair_D: np.ndarray, pair_Y: np.ndarray,
                   sample_weights: np.ndarray, *, weight: float,
                   total_weight: float) -> np.ndarray:
    """Return the pair-only gradient of weighted mean softplus loss.

    For loss=softplus(-y*w·D), dL/dw=-sigmoid(-y*w·D)*y*D. The common bias
    cancels in s_i-s_j and therefore is deliberately not represented here.
    """
    margin = np.clip(pair_Y * (pair_D @ w), -30.0, 30.0)
    coef = -(weight * sample_weights) / (
        total_weight * (1.0 + np.exp(margin)))
    return ((coef * pair_Y).astype(np.float32) @ pair_D).astype(np.float32)


# ---------------- 应用与启用 ----------------

APPLY_CHUNK = 2000  # R5：apply 分块大小（内存与单事务规模钳制，网络盘大事务易超时）


def _load(models_dir: Path, version: str) -> dict:
    if _VERSION_RE.fullmatch(version) is None:
        raise FileNotFoundError(f"personalizer version not found: {version}")
    p = Path(models_dir) / "personalizer" / f"{version}.npz"
    if not p.is_file():
        raise FileNotFoundError(f"personalizer version not found: {version}")
    model_bytes = p.read_bytes()
    z = np.load(io.BytesIO(model_bytes), allow_pickle=False)
    # 输出头类型（R14/ADR-035）：linear 是当前唯一可安全应用的头。
    meta: dict = {}
    meta_p = Path(models_dir) / "personalizer" / f"{version}.meta.json"
    if meta_p.is_file():
        try:
            loaded = json.loads(meta_p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
        except (ValueError, OSError):
            pass
    dim = int(z["w"].shape[0]) if z["w"].ndim == 1 else 0
    if dim != FEATURE_DIM:
        raise ValueError(
            f"feature dimension mismatch: model has {dim}, expected {FEATURE_DIM}")
    feature_schema = meta.get("feature_schema")
    label_schema = meta.get("label_schema")
    output = meta.get("output")
    if feature_schema != FEATURE_SCHEMA_ID:
        raise ValueError(
            "feature schema mismatch: model has "
            f"{feature_schema!r}, expected {FEATURE_SCHEMA_ID!r}")
    from app.services import preference_learning
    if label_schema not in (EXPECTED_LABEL_SCHEMA, preference_learning.LABEL_SCHEMA):
        raise ValueError(
            f"label schema mismatch: model has {label_schema!r}, expected "
            f"{EXPECTED_LABEL_SCHEMA!r}")
    if output != "linear":
        raise ValueError(f"unsupported model output contract: {output!r}")
    shared_arrays = {}
    if label_schema == preference_learning.LABEL_SCHEMA:
        try:
            shared_arrays = {name: float(z[name]) for name in (
                "base_scale", "like_threshold", "like_temperature")}
            shared_arrays["projection"] = z["projection"]
            preference_learning.validate_model({"w": z["w"], "b": float(z["b"]),
                "x_mean": z["x_mean"], "x_std": z["x_std"], **shared_arrays})
        except (KeyError, TypeError) as exc:
            raise ValueError("shared preference model is missing its parameter contract") from exc
    return {"w": z["w"], "b": float(z["b"]), "x_mean": z["x_mean"], "x_std": z["x_std"],
            **shared_arrays, "label_schema": label_schema,
            "output": output, "meta": meta,
            "model_hash": hashlib.sha256(model_bytes).hexdigest(),
            "training_manifest": (json.loads(str(z["training_manifest"].item()))
                                  if "training_manifest" in z else None)}


def apply_version(session: Session, models_dir: Path, version: str,
                  progress_cb=None) -> int:
    """对全部 identity 写 personalized_score；返回更新条数。

    R14：progress_cb(done, total)——total 为全库 identity 数（含无 embedding
    的跳过行），done 为已扫描行数；activate 任务据此展示细粒度进度。

    R5 大规模（ADR-024）：原实现一次性加载全库特征（数十万 × 514 维 =
    GB 级）+ 逐行 SELECT + 单事务提交，大库下不可行。改为 keyset 分块
    （id 递增翻页）：每块向量化打分 + SQLite UPSERT 批量写 + 立即提交；
    已是当前版本的行跳过（重复 apply 幂等且近零开销）。

    R6：块间 time.sleep(0.02) 留出读窗口——回滚日志模式（SMB 上无 WAL）
    写提交的 EXCLUSIVE 锁会挤占读请求；连续块提交曾让播放/浏览在应用
    模型期间近乎失去响应（用户实测）。代价是 apply 全程约多几秒。

    R14.1 修复：**移除"已是当前版本则跳过"的幂等优化**。R5 引入它时评分
    语义固定；R14 给 apply 加了去饱和——已 stamped 旧语义分数的行
    （如并列的 100.0）会被跳过而永久保留（用户重新部署+重新启用后仍见
    大片 100 的根因）。activate 已任务化（进度可见），无条件全量重算的
    成本可接受，正确性优先。

    R14.2：**两遍式 + 百分位映射**。第一遍分块扫描全库算 raw（不写库），
    第二遍按库内排名写入百分位分——百分位需要全局分布，必须两遍。
    progress_cb(done, total)：total = 2×identity 数（扫描 + 写入两相）。
    """
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    m = _load(models_dir, version)
    session.execute(update(FaceScore).values(
        personalized_score=None, pers_model_version=None))
    session.commit()
    total = session.execute(
        select(func.count()).select_from(FaceIdentity)).scalar_one()
    grand_total = total * 2  # 扫描 + 写入两相
    last_id = 0
    scanned = 0
    ids: list[int] = []
    raws: list[float] = []
    if progress_cb:
        progress_cb(0, grand_total)

    # ---- 第一遍：分块扫描全库，计算 raw（不写库）----
    while True:
        rows = session.execute(
            select(FaceIdentity.id, FaceIdentity.mean_embedding,
                   FaceScore.base_score, Face.quality_score)
            .outerjoin(FaceScore, FaceScore.identity_id == FaceIdentity.id)
            .outerjoin(Face, Face.id == FaceIdentity.rep_face_id)
            .where(FaceIdentity.id > last_id)
            .order_by(FaceIdentity.id)
            .limit(APPLY_CHUNK)).all()
        if not rows:
            break
        last_id = rows[-1][0]
        for iid, emb, base_score, quality in rows:
            if emb is None:
                continue  # fully-occluded：无干净样本 embedding，剔出个性化链路
            base = (base_score if base_score is not None else 50.0) / 100.0
            q = quality if quality is not None else 0.0
            x = np.concatenate([np.frombuffer(emb, dtype=np.float32),
                                np.array([base, q], dtype=np.float32)])
            ids.append(iid)
            raws.append(scoring_inputs.predict(m, x))
        scanned += len(rows)
        if progress_cb:
            progress_cb(min(scanned, total), grand_total)

    # ---- 百分位映射：raw 并列共享平均名次，单对象/全体并列显示中位 50。----
    n = len(ids)
    if n == 0:
        return 0
    raw_arr = np.asarray(raws, dtype=np.float64)
    scores = percentile_scores(raw_arr)

    # ---- 第二遍：分块 UPSERT（id 升序 = 扫描序，直接切片）----
    updated = 0
    for start in range(0, n, APPLY_CHUNK):
        chunk_ids = ids[start:start + APPLY_CHUNK]
        chunk_scores = scores[start:start + APPLY_CHUNK]
        payload = [{"identity_id": iid,
                    "personalized_score": float(sc),
                    "pers_model_version": version}
                   for iid, sc in zip(chunk_ids, chunk_scores)]
        stmt = sqlite_insert(FaceScore).values(payload)
        stmt = stmt.on_conflict_do_update(
            index_elements=[FaceScore.identity_id],
            set_={"personalized_score": stmt.excluded.personalized_score,
                  "pers_model_version": stmt.excluded.pers_model_version})
        session.execute(stmt)
        session.commit()
        updated += len(payload)
        if progress_cb:
            progress_cb(total + min(updated, total), grand_total)
        time.sleep(0.02)  # R6：写锁间歇，给在线读请求让出窗口
    if progress_cb:
        progress_cb(grand_total, grand_total)
    return updated


def active_version(session: Session) -> str | None:
    row = session.get(KVSetting, ACTIVE_KEY)
    if row is None:
        return None
    try:
        return json.loads(row.value)
    except ValueError:
        return None


def activate(session: Session, models_dir: Path, version: str,
             apply_progress=None, aggregate_progress=None, *,
             evaluation_run_id: int | None = None, model_hash: str | None = None) -> dict:
    """构建固定模型快照，并在发布事务内重新验证门禁；失败保留旧发布。"""
    from app.services import preference_evaluations

    previous_run = score_runs.active_run_id(session)
    model = _load(models_dir, version)
    release_update = None

    def validate():
        nonlocal release_update
        if hashlib.sha256((Path(models_dir) / "personalizer" / f"{version}.npz")
                          .read_bytes()).hexdigest() != model["model_hash"]:
            raise ValueError("model changed during activation")
        if model_hash is not None and model_hash != model["model_hash"]:
            raise ValueError("queued model hash no longer matches")
        if evaluation_run_id is not None:
            release_update = preference_evaluations.require_activation_evaluation(
                session, version, model["model_hash"], evaluation_run_id, models_dir=models_dir)

    def published(run):
        if release_update is not None:
            release_update.status = "published"
            release_update.published_run_id = run.id

    try:
        validate()
        if apply_progress is not None:
            count = session.execute(select(func.count()).select_from(FaceIdentity)
                                    .where(FaceIdentity.mean_embedding.is_not(None))).scalar_one()
            apply_progress(0, count * 2)
        run = score_runs.build_score_run(session, models_dir, version, model=model)
        score_runs.materialize_run(session, run.id, expected_previous_run=previous_run,
                                   before_publish=validate, after_publish=published)
    except Exception:
        session.rollback()
        raise
    if apply_progress is not None:
        total = run.expected_identities * 2
        apply_progress(total, total)
    if aggregate_progress is not None:
        aggregate_progress(run.expected_videos, run.expected_videos)
    return {"version": version, "videos_recomputed": run.expected_videos,
            "score_run_id": run.id}


def deactivate(session: Session, aggregate_progress=None) -> int:
    score_runs.deactivate_active_run(session)
    return len(set(session.execute(
        select(FaceIdentity.video_id).distinct()).scalars()))


def _json_safe(obj):
    """NaN/Inf → None：极端训练可能产出 NaN 指标（真实库 v1 即如此），而
    Starlette JSONResponse 是 allow_nan=False——带着 NaN 的 meta 会让
    GET /train/versions 直接 500。API 边界与导出包统一清洗。"""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj


# ---------------- 导入/导出（R11） ----------------

def export_version(models_dir: Path, version: str) -> tuple[bytes, str]:
    """导出一个版本为单个 zip（{version}.npz + {version}.meta.json）。

    轻量语义：用户偏好本体就是这个线性打分头 + 训练指标（几 KB），不含
    评分记录/面容库/DB——换机迁移偏好只需要这一个文件。返回 (zip字节, 文件名)。
    """
    if _VERSION_RE.fullmatch(version) is None:
        raise FileNotFoundError(f"personalizer version not found: {version}")
    out_dir = Path(models_dir) / "personalizer"
    npz_path = out_dir / f"{version}.npz"
    meta_path = out_dir / f"{version}.meta.json"
    if not (npz_path.is_file() and meta_path.is_file()):
        raise FileNotFoundError(f"personalizer version not found: {version}")
    try:
        meta = _json_safe(json.loads(meta_path.read_text(encoding="utf-8")))
    except ValueError as exc:
        raise ValueError(f"corrupt meta for {version}: {exc}") from exc
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(npz_path.name, npz_path.read_bytes())
        zf.writestr(meta_path.name, json.dumps(meta, ensure_ascii=False, indent=1))
    return buf.getvalue(), f"sophos-personalizer-{version}.zip"


def import_version(models_dir: Path, payload: bytes) -> dict:
    """导入导出包，落盘为新版本；返回新 meta。**不自动启用**（启用是显式动作）。

    校验：zip 结构、npz 数组齐全（w/b/x_mean/x_std）、数组间维度一致、
    特征维度 == FEATURE_DIM（跨特征定义的旧包拒绝，防启用后写坏分）、
    meta 含合法 version 字段。版本号沿用包内原号，与本库已有版本冲突时
    重编号为 max+1（meta.version 同步改写，其余训练指标原样保留）。
    """
    if len(payload) > _IMPORT_MAX_BYTES:
        raise ValueError("export archive too large")
    try:
        zf = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile as exc:
        raise ValueError("not a valid Sophos personalizer export (zip)") from exc
    npz_name = next((n for n in zf.namelist() if n.endswith(".npz")), None)
    meta_name = next((n for n in zf.namelist() if n.endswith(".meta.json")), None)
    if npz_name is None or meta_name is None:
        raise ValueError("export archive must contain a .npz and a .meta.json")
    try:
        meta = json.loads(zf.read(meta_name).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("corrupt meta.json in export archive") from exc
    if not isinstance(meta, dict):
        raise ValueError("corrupt meta.json in export archive")
    try:
        z = np.load(io.BytesIO(zf.read(npz_name)))
        w, x_mean, x_std = np.asarray(z["w"]), np.asarray(z["x_mean"]), np.asarray(z["x_std"])
        b = float(z["b"])
    except (zipfile.BadZipFile, KeyError, ValueError, TypeError) as exc:
        raise ValueError(
            "model archive is missing required arrays (w/b/x_mean/x_std)") from exc
    dim = int(w.shape[0]) if w.ndim == 1 else 0
    if dim <= 0 or x_mean.shape != (dim,) or x_std.shape != (dim,):
        raise ValueError("model arrays are inconsistent (w/x_mean/x_std)")
    if dim != FEATURE_DIM:
        raise ValueError(
            f"feature dimension mismatch: archive has {dim}, this Sophos expects "
            f"{FEATURE_DIM} (export likely from a version with a different "
            f"feature layout)")
    if meta.get("feature_schema") != FEATURE_SCHEMA_ID:
        raise ValueError("model archive feature schema is incompatible")
    from app.services import preference_learning
    if meta.get("label_schema") not in (EXPECTED_LABEL_SCHEMA, preference_learning.LABEL_SCHEMA):
        raise ValueError("model archive label schema is incompatible")
    if meta.get("output") != "linear":
        raise ValueError("model archive output contract is incompatible")
    shared_arrays = {}
    if meta.get("label_schema") == preference_learning.LABEL_SCHEMA:
        try:
            shared_arrays = {name: float(z[name]) for name in (
                "base_scale", "like_threshold", "like_temperature")}
            shared_arrays["projection"] = z["projection"]
            preference_learning.validate_model({"w": w, "b": b, "x_mean": x_mean,
                                                 "x_std": x_std, **shared_arrays})
        except (KeyError, TypeError) as exc:
            raise ValueError("shared preference archive is missing its parameter contract") from exc
    if _VERSION_RE.fullmatch(str(meta.get("version") or "")) is None:
        raise ValueError("meta.json is missing a valid 'version' field")

    from app.services import model_files
    return model_files.write_version(models_dir, {
        "w": w, "b": np.float64(b) if shared_arrays else np.float32(b),
        "x_mean": x_mean, "x_std": x_std, **shared_arrays,
        **({"training_manifest": z["training_manifest"]} if "training_manifest" in z else {})},
        meta, preferred=str(meta["version"]))


def version_exists(models_dir: Path, version: str) -> bool:
    """版本是否存在（R14：activate 任务化后 API 层的同步预检）。"""
    if _VERSION_RE.fullmatch(version) is None:
        return False
    return (Path(models_dir) / "personalizer" / f"{version}.npz").is_file()


def list_versions(models_dir: Path) -> list[dict]:
    out_dir = Path(models_dir) / "personalizer"
    versions = []
    # R14.3 修复：按**数字**版本号排序（旧实现按文件名字典序——v10 排在 v2
    # 前，反转后 v10+ 被挤到列表尾部，看起来像"新训练的模型没出现在列表中"，
    # 用户定位）。非数字尾缀（手工文件）排最前，反转后落最后。
    # 注意 Path.stem 只剥最后一个后缀："v10.meta.json".stem == "v10.meta"
    # （首轮修复即栽在此——isdigit 恒 False，排序退化回字典序）。
    # 用正则从完整文件名提取版本号。
    _ver_num = re.compile(r"^v(\d+)\.")

    def _num(p: Path) -> int:
        m = _ver_num.match(p.name)
        return int(m.group(1)) if m else -1

    for meta_path in sorted(out_dir.glob("v*.meta.json"), key=_num):
        try:
            meta = _json_safe(json.loads(meta_path.read_text(encoding="utf-8")))
        except (ValueError, OSError):
            continue
        if not isinstance(meta, dict) or not meta.get("version"):
            continue  # 手工杂项/缺 version 字段的文件不可激活/导出，不入列表
        versions.append(meta)
    return list(reversed(versions))  # 新版本在前
