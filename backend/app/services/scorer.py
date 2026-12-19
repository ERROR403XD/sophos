"""基础颜值打分（M4 实现）。

设计（docs/ARCHITECTURE.md、ADR-006）：
- 模型：SCUT-FBP5500 预训练 ResNet-18 回归（beauty_scut.onnx，
  由 scripts/convert_beauty_model.py 从 HF Gustrd 权重导出，MIT 许可）
- 输入：原帧 bbox 裁剪（外扩 25% 近似训练集"整张正脸照"构图）
  → 短边 resize 256 → 中心裁 224 → /255 → ImageNet 均值方差归一化（RGB, NCHW）
- 输出：raw ∈ ~[1,5]，线性映射 0-100：`clamp((raw-1)/4*100, 0, 100)`
- 版本化：face_score.base_score + base_model_version；接口抽象可换模型

与 insightface 对齐 112 图的区别：本模型训练集是整张正脸照（含发型/背景边距），
因此不喂 arcface 对齐图，而是原帧带边距 bbox 裁剪。
"""
from __future__ import annotations

import logging
import math
from pathlib import Path

import cv2
import numpy as np

IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
MODEL_VERSION = "scut_resnet18_v1"
PREPROCESS_VERSION = "scut-short256-center224-cv2-linear-rgb-imagenet-v1"
CROP_VERSION = "bbox-margin025-truncate-clamp-v1"


def scoring_crop(img_bgr: np.ndarray, bbox: tuple[float, float, float, float],
                 margin: float = 0.25) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """保留基础评分原有整数取整、边缘截断和外扩语义。"""
    h, w = img_bgr.shape[:2]
    x1, y1, x2, y2 = bbox
    bw, bh = x2 - x1, y2 - y1
    mx, my = bw * margin / 2, bh * margin / 2
    x1, y1 = max(0, int(x1 - mx)), max(0, int(y1 - my))
    x2, y2 = min(w, int(x2 + mx)), min(h, int(y2 + my))
    if x2 - x1 < 8 or y2 - y1 < 8:
        raise ValueError("face crop too small")
    return img_bgr[y1:y2, x1:x2].copy(), (x1, y1, x2, y2)


def preprocess_scoring_crop(crop: np.ndarray) -> np.ndarray:
    """已裁剪的评分像素进入 SCUT 的唯一预处理入口。"""
    if crop.ndim != 3 or crop.shape[2] != 3 or min(crop.shape[:2]) < 8:
        raise ValueError("invalid scoring crop")

    # 短边 resize 到 256
    ch, cw = crop.shape[:2]
    scale = 256.0 / min(ch, cw)
    crop = cv2.resize(crop, (max(224, int(round(cw * scale))), max(224, int(round(ch * scale)))))
    # 中心裁 224
    ch, cw = crop.shape[:2]
    x0, y0 = (cw - 224) // 2, (ch - 224) // 2
    crop = crop[y0:y0 + 224, x0:x0 + 224]

    x = crop[:, :, ::-1].astype(np.float32) / 255.0  # BGR→RGB
    x = (x - IMAGENET_MEAN) / IMAGENET_STD
    return x.transpose(2, 0, 1)[None].copy()  # NCHW


def preprocess_bgr_crop(img_bgr: np.ndarray, bbox: tuple[float, float, float, float],
                        margin: float = 0.25, size: int = 224) -> np.ndarray:
    """bbox 外扩裁剪后复用冻结特征的同一预处理。"""
    crop, _ = scoring_crop(img_bgr, bbox, margin)
    return preprocess_scoring_crop(crop)


class BaseScorer:
    """SCUT-FBP5500 基础颜值打分器（ONNX）。"""

    version = MODEL_VERSION

    def __init__(self, model_path: str | Path, providers=None):
        import onnxruntime as ort

        from app.services.face_engine import ort_session_options

        self.session = ort.InferenceSession(str(model_path), providers=providers,
                                            sess_options=ort_session_options())
        self.input_name = self.session.get_inputs()[0].name

    def score_raw(self, img_bgr: np.ndarray, bbox: tuple[float, float, float, float]) -> float:
        """原始模型输出（约 1-5 分制）。"""
        blob = preprocess_bgr_crop(img_bgr, bbox)
        out = np.asarray(self.session.run(None, {self.input_name: blob})[0]).reshape(-1)[0]
        return _finite_raw(float(out))

    def score(self, img_bgr: np.ndarray, bbox: tuple[float, float, float, float]) -> float:
        """映射到 0-100。"""
        raw = _finite_raw(self.score_raw(img_bgr, bbox))
        return float(round((min(5.0, max(1.0, raw)) - 1.0) / 4.0 * 100.0, 1))


def _finite_raw(raw: float) -> float:
    if not math.isfinite(raw):
        raise ValueError("non-finite base score")
    return raw


def score_samples(scorer, image, samples) -> None:
    """异常输出和过小裁剪均保留样本，基础分记为缺失。"""
    if scorer is None:
        return
    for sample in samples:
        try:
            value = scorer.score(image, sample.bbox)
            if not 0 <= value <= 100:
                raise ValueError("invalid base score")
            sample.base_score = value
        except ValueError as exc:
            sample.base_score = None
            logging.getLogger(__name__).warning("skipping base score: %s", exc)
