"""人脸引擎：ONNX 推理统一封装（M3 实现；R1 调整面容准入，ADR-014）。

流水线（docs/ARCHITECTURE.md §1、ADR-004/005/014）：
  检测(SCRFD det_500m/det_10g)
  → 样本级门控：尺寸(min_face) / 截断(出画>20%边长剔除) / 质量(拉普拉斯×尺寸≥min_quality)
    / 姿态(5 点启发式 yaw/pitch，只剔极端角度)
  → 5 点对齐 112×112（ArcFace 标准参考点）
  → genderage 记录 female_prob（**不再做样本级过滤**——P1 根因；
    女性裁决改为聚类后 identity 级投票，见 pipeline._gender_filter）
  → 遮挡提示 occlusion_score（下半区低纹理启发式，仅记录不剔除，P2）
  → MobileFaceNet(w600k_mbf) 512 维 embedding（L2 归一化）

约定：
- 模型文件位于 data/models/（清单见 data/models/README.md）
- 引擎进程内单例（pipeline.get_face_engine），接口与具体模型解耦；
  单元测试可用"假引擎"（固定输出）隔离 ONNX 依赖
- SCRFD 解码：9 输出（3 stride × [score, bbox, kps]），anchor center ± dist×stride，
  NMS IoU 0.4 —— 与 insightface 官方 scrfd 后处理一致
- 姿态为启发式（±10° 量级精度），阈值放宽只剔极端；
  定标工具 scripts/probe_pose.py（真实片源人工核对）
"""
from __future__ import annotations

import math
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
    """通过样本级门控（尺寸/截断/质量/姿态）后的候选样本。

    R1(ADR-014)：性别不再做样本级过滤，female_prob 仅为记录值
    （identity 级裁决在聚类后进行）；occlusion_score 仅为提示值。
    """
    bbox: tuple[float, float, float, float]
    det_score: float
    quality_score: float
    female_prob: float
    timestamp_sec: float
    aligned: np.ndarray  # 112×112 BGR
    embedding: np.ndarray  # (512,) float32, L2 norm
    pose_yaw: float | None = None    # 度（右偏为正，仅审计/偏好排序用）
    pose_pitch: float | None = None  # 度（低头为正）
    pose_class: str | None = None    # frontal | near | side
    occlusion_score: float | None = None  # 0-1，≥0.6 视为疑似遮挡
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


# ---------------- R1(P2)：截断 / 姿态 / 遮挡启发式 ----------------

def is_truncated(bbox: tuple[float, float, float, float],
                 frame_w: int, frame_h: int, ratio: float = 0.2) -> bool:
    """bbox 任一边出画超过自身边长 ratio（默认 20%）→ 不完整人脸，剔除。"""
    x1, y1, x2, y2 = bbox
    w_box, h_box = x2 - x1, y2 - y1
    over_l = max(0.0, -x1)
    over_r = max(0.0, x2 - frame_w)
    over_t = max(0.0, -y1)
    over_b = max(0.0, y2 - frame_h)
    return (over_l > ratio * w_box or over_r > ratio * w_box
            or over_t > ratio * h_box or over_b > ratio * h_box)


# yaw 经验放大系数：asym=(dL-dR)/(dL+dR) → yaw=arcsin(asym)×AMP。
# 依据：正脸 asym≈±0.1、3/4 侧≈0.5、近全侧≈0.85；×1.5 后分别 ≈9°/45°/87°，
# 与肉眼角度量级吻合（scripts/probe_pose.py 真实片源定标可调）。
YAW_AMP = 1.5

# 简化 3D 面部模型反解 pitch 的形状参数（相对 eye→nose 垂直距 h1）：
# 鼻尖前凸 a·h1、嘴相对鼻的深度差 b·h1；r(φ)=(C·cosφ+b·sinφ)/(cosφ−a·sinφ) 单调增。
_PITCH_A, _PITCH_B = 0.6, 0.3
# ArcFace 模板标准比例 (nose→mouth 垂直距)/(eye_center→nose 垂直距) ≈ 1.02
PITCH_STD_RATIO = (((92.2041 + 92.3655) / 2) - 71.7366) / (71.7366 - ((51.6963 + 51.5014) / 2))


def estimate_pose(kps: np.ndarray) -> tuple[float, float, str]:
    """5 点启发式姿态估计（原图坐标）：返回 (yaw_deg, pitch_deg, pose_class)。

    yaw：dL=|nose.x−le.x|、dR=|re.x−nose.x|，asym=(dL−dR)/(dL+dR)，arcsin×经验放大。
    pitch：r=(nose→mouth 垂直距)/(eye_center→nose 垂直距) 与 ArcFace 标准比例的偏差，
    按简化 3D 模型二分反解。**低头为正**：低头使下颌远离镜头、投影鼻→嘴距被压缩
    （r < 标准比例）→ 反解角取负号后为正（真实片源 probe_pose.py 目检定标）。
    pose_class：frontal |yaw|≤15、near ≤45、side 其余。
    精度 ±10° 量级，只用于剔除极端角度（阈值放宽，见 SOPHOS_MAX_YAW/PITCH_DEG）。
    """
    le, re, nose, ml, mr = (np.asarray(p, dtype=np.float64) for p in kps[:5])
    # ---- yaw ----
    dL = abs(nose[0] - le[0])
    dR = abs(re[0] - nose[0])
    asym = (dL - dR) / max(1e-6, dL + dR)
    yaw = math.degrees(math.asin(np.clip(asym, -1.0, 1.0))) * YAW_AMP
    # ---- pitch ----
    eye_y = (le[1] + re[1]) / 2.0
    mouth_y = (ml[1] + mr[1]) / 2.0
    den = nose[1] - eye_y
    pitch = 0.0
    if abs(den) > 1e-3 and mouth_y > nose[1] > eye_y:
        r = (mouth_y - nose[1]) / den
        lo, hi = -55.0, 55.0  # 模型分母在 ±59° 外变号，够覆盖 40° 剔除阈值

        def _r(phi_deg: float) -> float:
            phi = math.radians(phi_deg)
            c, s = math.cos(phi), math.sin(phi)
            return (PITCH_STD_RATIO * c + _PITCH_B * s) / max(1e-6, c - _PITCH_A * s)

        if r <= _r(lo):
            pitch = lo
        elif r >= _r(hi):
            pitch = hi
        else:
            for _ in range(40):  # 二分：r(φ) 单调增
                mid = (lo + hi) / 2.0
                if _r(mid) < r:
                    lo = mid
                else:
                    hi = mid
            pitch = (lo + hi) / 2.0
    a = abs(yaw)
    pose_class = "frontal" if a <= 15 else ("near" if a <= 45 else "side")
    return round(yaw, 2), round(-pitch, 2), pose_class  # 取负：低头（r 小）为正


def occlusion_score(aligned: np.ndarray) -> float:
    """遮挡启发式 0-1：对齐 112 图下半区（嘴/下巴）相对眼部带的纹理缺失程度。

    口罩/面罩等会使 y∈[64,112] 的灰度方差与边缘密度显著低于 y∈[36,64]（眼部带，
    天然含睫毛/眉毛高纹理）。比值 r≥0.55 视为正常（0 分），≤0.15 视为强遮挡（1 分），
    线性过渡。仅作提示：不剔除任何样本（库内保留语义，ADR-014 遮挡三规则）。
    """
    gray = cv2.cvtColor(aligned, cv2.COLOR_BGR2GRAY).astype(np.float32)
    upper = gray[36:64]
    lower = gray[64:112]
    var_u, var_l = float(upper.var()), float(lower.var())
    lap_u = float(np.abs(cv2.Laplacian(upper, cv2.CV_32F)).mean())
    lap_l = float(np.abs(cv2.Laplacian(lower, cv2.CV_32F)).mean())

    def _deficit(ratio: float) -> float:
        return float(np.clip((0.55 - ratio) / 0.40, 0.0, 1.0))

    s = 0.5 * _deficit(var_l / max(1e-6, var_u)) + 0.5 * _deficit(lap_l / max(1e-6, lap_u))
    return round(s, 4)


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

    # ---- 组合流水线：单帧 → 候选样本（性别裁决上移至 identity 级，R1/ADR-014）----
    def process_frame(self, img_bgr: np.ndarray, timestamp_sec: float = 0.0,
                      det_thresh: float = 0.5, min_face: int = 64,
                      min_quality: float = 0.15,
                      max_yaw_deg: float = 80.0, max_pitch_deg: float = 40.0
                      ) -> list[FaceSample]:
        """单帧 → 通过样本级门控的候选样本（男女都保留，供聚类后 identity 级裁决）。

        门控顺序（先廉价后昂贵）：尺寸 → 截断 → 质量 → 姿态 → 对齐+推理。
        female_prob / occlusion_score 只记录不裁决（P1/P2）。
        """
        frame_h, frame_w = img_bgr.shape[:2]
        samples: list[FaceSample] = []
        for det in self.detect(img_bgr, det_thresh=det_thresh):
            x1, y1, x2, y2 = det.bbox
            if min(x2 - x1, y2 - y1) < min_face:
                continue
            if is_truncated(det.bbox, frame_w, frame_h):
                continue
            q = quality_score(img_bgr, det.bbox)
            if q < min_quality:
                continue
            yaw, pitch, pose_class = estimate_pose(det.kps)
            if abs(yaw) > max_yaw_deg or abs(pitch) > max_pitch_deg:
                continue
            aligned = align_face(img_bgr, det.kps)
            samples.append(FaceSample(
                bbox=det.bbox, det_score=det.det_score, quality_score=q,
                female_prob=self.female_prob(aligned),
                timestamp_sec=timestamp_sec,
                aligned=aligned, embedding=self.embed(aligned),
                pose_yaw=yaw, pose_pitch=pitch, pose_class=pose_class,
                occlusion_score=occlusion_score(aligned)))
        return samples


def softmax(x: np.ndarray) -> np.ndarray:
    e = np.exp(x - np.max(x))
    return e / e.sum()
