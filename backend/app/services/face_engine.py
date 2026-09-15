"""人脸引擎：ONNX 推理统一封装（M3 实现）。

流水线（docs/ARCHITECTURE.md §1、ADR-004/005）：
  检测(SCRFD det_500m/det_10g) → 5 点对齐 112×112（ArcFace 标准参考点）
  → genderage 性别过滤（gender 0=女 1=男，female_prob >= SOPHOS_FEMALE_THRESHOLD 才保留）
  → 质量过滤（bbox >= SOPHOS_MIN_FACE_SIZE 且拉普拉斯清晰度）
  → MobileFaceNet(w600k_mbf) 512 维 embedding（L2 归一化）

约定：
- 模型文件位于 data/models/（清单见 data/models/README.md）
- 引擎进程内单例（pipeline.get_face_engine），接口与具体模型解耦；
  单元测试可用"假引擎"（固定输出）隔离 ONNX 依赖
- SCRFD 解码：9 输出（3 stride × [score, bbox, kps]），anchor center ± dist×stride，
  NMS IoU 0.4 —— 与 insightface 官方 scrfd 后处理一致
"""
from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np
from pathlib import Path

# ArcFace 112×112 标准 5 点（le, re, nose, mouth_l, mouth_r）
ARCFACE_SRC = np.array(
    [[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366],
     [41.5493, 92.3655], [70.7299, 92.2041]], dtype=np.float32)


def _dim(v, default: int = 640) -> int:
    """onnxruntime 的动态维度可能是字符串，这里统一收敛为 int。"""
    return int(v) if isinstance(v, int) and v > 0 else default


@dataclass
class Detection:
    bbox: tuple[float, float, float, float]  # x1,y1,x2,y2（原图坐标）
    det_score: float
    kps: np.ndarray  # (5,2)


@dataclass
class FaceSample:
    """通过性别+质量过滤后的可入库样本。"""
    bbox: tuple[float, float, float, float]
    det_score: float
    quality_score: float
    female_prob: float
    timestamp_sec: float
    aligned: np.ndarray  # 112×112 BGR
    embedding: np.ndarray  # (512,) float32, L2 norm
    base_score: float | None = None  # M4：流水线注入的颜值分（0-100）


def _nms(boxes: np.ndarray, scores: np.ndarray, iou_thresh: float = 0.4) -> list[int]:
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size > 0:
        i = order[0]
        keep.append(int(i))
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(boxes[i, 0], boxes[rest, 0])
        yy1 = np.maximum(boxes[i, 1], boxes[rest, 1])
        xx2 = np.minimum(boxes[i, 2], boxes[rest, 2])
        yy2 = np.minimum(boxes[i, 3], boxes[rest, 3])
        w = np.maximum(0.0, xx2 - xx1)
        h = np.maximum(0.0, yy2 - yy1)
        inter = w * h
        area_i = (boxes[i, 2] - boxes[i, 0]) * (boxes[i, 3] - boxes[i, 1])
        area_r = (boxes[rest, 2] - boxes[rest, 0]) * (boxes[rest, 3] - boxes[rest, 1])
        iou = inter / np.maximum(1e-9, area_i + area_r - inter)
        order = rest[iou <= iou_thresh]
    return keep


def _letterbox(img: np.ndarray, size: tuple[int, int]) -> tuple[np.ndarray, float, int, int]:
    """等比缩放并 pad 到 size，返回 (blob 源图, scale, pad_x, pad_y)。"""
    h, w = img.shape[:2]
    tw, th = size
    scale = min(tw / w, th / h)
    nw, nh = int(round(w * scale)), int(round(h * scale))
    resized = cv2.resize(img, (nw, nh)) if (nw, nh) != (w, h) else img.copy()
    padded = np.zeros((th, tw, 3), dtype=np.uint8)
    pad_x, pad_y = (tw - nw) // 2, (th - nh) // 2
    padded[pad_y:pad_y + nh, pad_x:pad_x + nw] = resized
    return padded, scale, pad_x, pad_y


class SCRFD:
    """SCRFD 检测器（det_500m / det_10g，带 5 点关键点）。"""

    STRIDES = (8, 16, 32)

    def __init__(self, model_path: str | Path, providers=None):
        import onnxruntime as ort

        self.session = ort.InferenceSession(str(model_path), providers=providers)
        inp = self.session.get_inputs()[0]
        self.input_name = inp.name
        self.input_size = (_dim(inp.shape[2]), _dim(inp.shape[3]))  # (h, w)
        self.num_anchors = 2  # det_500m / det_10g 均为 2 anchor 版本

    def detect(self, img_bgr: np.ndarray, det_thresh: float = 0.5) -> list[Detection]:
        h0, w0 = img_bgr.shape[:2]
        padded, scale, pad_x, pad_y = _letterbox(img_bgr, self.input_size)
        blob = cv2.dnn.blobFromImage(padded, 1.0 / 128.0, swapRB=True)  # SCRFD: /128, RGB, no mean
        outs = self.session.run(None, {self.input_name: blob})
        fmc = 3  # score/bbox/kps × 3 strides

        ih, iw = self.input_size
        all_boxes, all_scores, all_kpss = [], [], []
        for idx, stride in enumerate(self.STRIDES):
            scores = outs[idx]
            bbox_preds = outs[idx + fmc] * stride
            kps_preds = outs[idx + fmc * 2] * stride
            fh, fw = ih // stride, iw // stride
            K = fh * fw
            A = self.num_anchors
            # (fh,fw,2) 先展平成 (K,2) 再复制 anchor —— 顺序必须与 ONNX 展平一致
            centers = np.stack(np.mgrid[:fh, :fw][::-1], axis=-1).reshape(-1, 2) * stride
            centers = np.stack([centers] * A, axis=1).reshape(-1, 2)  # (K*A,2) cell-major

            s = scores.reshape(K * A, 1)
            b = bbox_preds.reshape(K * A, 4)
            p = kps_preds.reshape(K * A, 5, 2)
            mask = (s[:, 0] > det_thresh)
            if not mask.any():
                continue
            c, bb, pp, ss = centers[mask], b[mask], p[mask], s[mask]
            boxes = np.stack([c[:, 0] - bb[:, 0], c[:, 1] - bb[:, 1],
                              c[:, 0] + bb[:, 2], c[:, 1] + bb[:, 3]], axis=1)
            kpss = c[:, None, :] + pp
            all_boxes.append(boxes)
            all_scores.append(ss)
            all_kpss.append(kpss)

        results: list[Detection] = []
        if not all_boxes:
            return results
        boxes = np.concatenate(all_boxes)
        scores = np.concatenate(all_scores)[:, 0]
        kpss = np.concatenate(all_kpss)
        keep = _nms(boxes, scores)
        for i in keep:
            x1, y1, x2, y2 = boxes[i]
            # 映射回原图坐标（letterbox 逆变换）
            bx = ((x1 - pad_x) / scale, (y1 - pad_y) / scale,
                  (x2 - pad_x) / scale, (y2 - pad_y) / scale)
            bk = (kpss[i] - np.array([pad_x, pad_y])) / scale
            results.append(Detection(bbox=bx, det_score=float(scores[i]), kps=bk.astype(np.float32)))
        return results


def align_face(img_bgr: np.ndarray, kps: np.ndarray, size: int = 112) -> np.ndarray:
    """按 5 点做相似变换对齐到 ArcFace 标准位置。"""
    src = ARCFACE_SRC if size == 112 else ARCFACE_SRC * (size / 112.0)
    m, _ = cv2.estimateAffinePartial2D(kps.reshape(5, 2).astype(np.float32), src)
    if m is None:
        raise ValueError("alignment failed (bad keypoints)")
    return cv2.warpAffine(img_bgr, m, (size, size))


def quality_score(img_bgr: np.ndarray, bbox: tuple[float, float, float, float]) -> float:
    """启发式质量分 0-1：拉普拉斯清晰度（人脸区域）× 尺寸因子。"""
    x1, y1, x2, y2 = [int(round(v)) for v in bbox]
    h, w = img_bgr.shape[:2]
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    if x2 - x1 < 4 or y2 - y1 < 4:
        return 0.0
    crop = cv2.cvtColor(img_bgr[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    blur = cv2.Laplacian(crop, cv2.CV_64F).var()
    sharp = min(1.0, blur / 200.0)
    size_factor = min(1.0, min(x2 - x1, y2 - y1) / 128.0)
    return float(round(sharp * size_factor, 4))


class FaceEngine:
    """三模型组合引擎：检测 → 对齐 → 性别 → 特征。"""

    def __init__(self, models_dir: str | Path,
                 det_name: str = "det_500m.onnx",
                 emb_name: str = "w600k_mbf.onnx",
                 gender_name: str = "genderage.onnx",
                 providers=None):
        models_dir = Path(models_dir)
        for name in (det_name, emb_name, gender_name):
            if not (models_dir / name).is_file():
                raise FileNotFoundError(
                    f"model not found: {models_dir / name} "
                    f"(run scripts/download_models.py, see data/models/README.md)")
        self.detector = SCRFD(models_dir / det_name, providers=providers)
        import onnxruntime as ort

        providers = providers or ["CPUExecutionProvider"]
        self.emb_session = ort.InferenceSession(str(models_dir / emb_name), providers=providers)
        self.gender_session = ort.InferenceSession(str(models_dir / gender_name), providers=providers)

    # ---- 单模型接口 ----
    def detect(self, img_bgr: np.ndarray, det_thresh: float = 0.5) -> list[Detection]:
        return self.detector.detect(img_bgr, det_thresh=det_thresh)

    def align(self, img_bgr: np.ndarray, kps: np.ndarray) -> np.ndarray:
        return align_face(img_bgr, kps)

    def female_prob(self, aligned: np.ndarray) -> float:
        """genderage：输入 96×96、raw 0-255、RGB（探针实测：RGB 置信度 0.999，
        BGR 退化为 0.46 均匀输出；注意 aligned 为 BGR，需翻转）。
        输出 fc1=[g0, g1, age/100]，gender 0=女 1=男（lena 实测 index0=女 0.999）。"""
        x = cv2.resize(aligned, (96, 96)).astype(np.float32)
        blob = x[:, :, ::-1].transpose(2, 0, 1)[None].copy()  # BGR→RGB, NCHW
        g_in = self.gender_session.get_inputs()[0].name
        out = np.asarray(self.gender_session.run(None, {g_in: blob})[0]).reshape(-1)
        logits = out[:2]
        probs = softmax(logits)
        return float(probs[0])

    def embed(self, aligned: np.ndarray) -> np.ndarray:
        """MobileFaceNet：insightface ArcFace 标准预处理 (x-127.5)/127.5、RGB、112×112。"""
        x = (aligned[:, :, ::-1].astype(np.float32) - 127.5) / 127.5
        blob = x.transpose(2, 0, 1)[None].copy()
        e_in = self.emb_session.get_inputs()[0].name
        out = self.emb_session.run(None, {e_in: blob})[0]
        vec = np.asarray(out).reshape(-1).astype(np.float32)
        return vec / max(1e-9, float(np.linalg.norm(vec)))

    # ---- 组合流水线：单帧 → 女性样本 ----
    def process_frame(self, img_bgr: np.ndarray, timestamp_sec: float = 0.0,
                      det_thresh: float = 0.5, min_face: int = 64,
                      female_threshold: float = 0.5) -> list[FaceSample]:
        samples: list[FaceSample] = []
        for det in self.detect(img_bgr, det_thresh=det_thresh):
            x1, y1, x2, y2 = det.bbox
            if min(x2 - x1, y2 - y1) < min_face:
                continue
            aligned = align_face(img_bgr, det.kps)
            fp = self.female_prob(aligned)
            if fp < female_threshold:
                continue
            q = quality_score(img_bgr, det.bbox)
            if q <= 0.0:
                continue
            samples.append(FaceSample(
                bbox=det.bbox, det_score=det.det_score, quality_score=q,
                female_prob=fp, timestamp_sec=timestamp_sec,
                aligned=aligned, embedding=self.embed(aligned)))
        return samples


def softmax(x: np.ndarray) -> np.ndarray:
    e = np.exp(x - np.max(x))
    return e / e.sum()
