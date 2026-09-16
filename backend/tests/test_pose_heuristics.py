"""R1(P2) 姿态/截断/遮挡/质量门启发式测试（纯函数，无需模型）。

定标背景见 docs/PLAN_v1.0.1.md §2.2 与 scripts/probe_pose.py。
"""
import cv2
import numpy as np
import pytest

from app.services.face_engine import (
    PITCH_STD_RATIO,
    estimate_pose,
    is_truncated,
    occlusion_score,
    quality_score,
)


def _kps(le, re, nose, ml, mr):
    return np.array([le, re, nose, ml, mr], dtype=np.float32)


def test_pitch_std_ratio_matches_arcface_template():
    # (nose→mouth)/(eye_center→nose) ≈ 1.02（模板实测值）
    assert 0.95 < PITCH_STD_RATIO < 1.10


def test_pose_frontal():
    yaw, pitch, cls = estimate_pose(
        _kps([40, 50], [80, 50], [60, 70], [45, 90], [75, 90]))
    assert abs(yaw) <= 15
    assert abs(pitch) <= 15
    assert cls == "frontal"


def test_pose_left_right_symmetry():
    # 精确镜像关键点（绕 x=60 翻转）→ yaw 量级一致、方向相反
    left = _kps([40, 50], [80, 50], [48, 68], [68, 88], [40, 92])   # nose 靠左眼 → 左转头
    right = _kps([40, 50], [80, 50], [72, 68], [52, 88], [80, 92])  # nose 靠右眼 → 右转头
    yl, pl, cl = estimate_pose(left)
    yr, pr, cr = estimate_pose(right)
    assert cl == "side" and cr == "side"
    assert yl < -30 and yr > 30          # 方向相反
    assert abs(yl) == pytest.approx(abs(yr), rel=0.1)  # 镜像对称量级一致


def test_pose_pitch_direction():
    # 低头：下颌远离镜头，投影鼻→嘴距被压缩（r<标准比例）→ 正 pitch
    down = _kps([40, 50], [80, 50], [60, 70], [45, 84], [75, 84])   # r=14/20=0.70
    # 抬头：下颌朝镜头，鼻→嘴投影拉长 → 负 pitch
    up = _kps([40, 50], [80, 50], [60, 65], [45, 95], [75, 95])     # r=30/15=2.0
    _, p_down, _ = estimate_pose(down)
    _, p_up, _ = estimate_pose(up)
    assert p_down > 0 and p_up < 0
    assert abs(p_down) <= 45 and abs(p_up) <= 45  # 均未到剔除阈值


def test_is_truncated():
    # 左边出画 30px > 20%×110px → 截断
    assert is_truncated((-30, 10, 80, 150), 640, 480)
    # 右边出画超过 20%
    assert is_truncated((550, 10, 670, 150), 640, 480)
    # 底边出画（半张脸出画场景）：出画 25px > 20%×100px
    assert is_truncated((100, 400, 220, 505), 640, 480)
    # 完全在画内（轻微出界 <20% 不剔）
    assert not is_truncated((10, 10, 130, 150), 640, 480)
    assert not is_truncated((-5, 10, 115, 150), 640, 480)  # 5px < 24px 容限


def _aligned_face(lower_values) -> np.ndarray:
    """合成对齐 112 图：眼部带固定高纹理，下半区按参数填充。"""
    rng = np.random.default_rng(7)
    img = np.full((112, 112, 3), 128, dtype=np.uint8)
    img[36:64] = rng.integers(60, 200, (28, 112, 3))  # 眼部带：高方差+高边缘
    img[64:112] = lower_values
    return img


def test_occlusion_score_normal_vs_masked():
    rng = np.random.default_rng(11)
    normal = _aligned_face(rng.integers(80, 180, (48, 112, 3)))  # 下半区正常纹理
    masked = _aligned_face(np.full((48, 112, 3), 150, dtype=np.uint8))  # 口罩：均匀色
    s_normal = occlusion_score(normal)
    s_masked = occlusion_score(masked)
    assert 0.0 <= s_normal <= 1.0 and 0.0 <= s_masked <= 1.0
    assert s_normal < 0.3          # 正常下半区 → 提示为"干净"
    assert s_masked > 0.6          # 均匀下半区 → 强遮挡提示
    assert s_masked - s_normal > 0.4


def test_quality_gate_threshold_semantics():
    """质量分构造：模糊（低拉普拉斯方差）+ 小尺寸 < min_quality(0.15)。"""
    rng = np.random.default_rng(3)
    sharp = (rng.integers(0, 255, (200, 200, 3))).astype(np.uint8)
    blurry = cv2.GaussianBlur(sharp, (31, 31), 0)
    q_sharp = quality_score(sharp, (10, 10, 200, 200))
    q_blurry_small = quality_score(blurry, (10, 10, 60, 60))
    assert q_sharp > 0.5
    assert q_blurry_small < 0.15  # 低于默认质量门
