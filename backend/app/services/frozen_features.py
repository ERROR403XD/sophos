"""开发实验用冻结视觉表示；不进入识别、发布或基础分更新链。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time

import cv2
import numpy as np
from PIL import Image

from app.services.scorer import IMAGENET_MEAN, IMAGENET_STD, PREPROCESS_VERSION, preprocess_scoring_crop

MODEL_NAMES = ("scut", "clip", "dinov2-small", "dinov3-vits16")


def checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def dino_preprocess(image_bgr: np.ndarray, name: str) -> np.ndarray:
    image = Image.fromarray(image_bgr[:, :, ::-1])
    if name == "dinov2-small":
        width, height = image.size
        if width <= height:
            dimensions = (256, int(256 * height / width))
        else:
            dimensions = (int(256 * width / height), 256)
        image = image.resize(dimensions, Image.Resampling.BICUBIC)
        left, top = (image.width - 224) // 2, (image.height - 224) // 2
        image = image.crop((left, top, left + 224, top + 224))
    elif name == "dinov3-vits16":
        image = image.resize((224, 224), Image.Resampling.BILINEAR)
    else:
        raise ValueError("unknown frozen feature model")
    values = np.asarray(image).astype(np.float32) / 255
    return ((values - IMAGENET_MEAN) / IMAGENET_STD).transpose(2, 0, 1)[None].copy()


def learning_input(feature: np.ndarray, base_score: float) -> np.ndarray:
    values = np.asarray(feature, dtype=np.float64)
    if values.ndim != 1 or values.size not in (384, 512) or not np.isfinite(values).all():
        raise ValueError("invalid frozen visual feature")
    if not np.isfinite(base_score) or not 0 <= base_score <= 100:
        raise ValueError("invalid preserved base score")
    result = np.zeros(514, dtype=np.float64)
    result[:values.size] = values
    result[512] = base_score / 100
    return result


class FrozenFeatureModel:
    def __init__(self, name: str, models: Path, downloads: Path, variant: str = "float"):
        import onnxruntime as ort

        if name not in MODEL_NAMES or variant not in ("float", "quantized"):
            raise ValueError("unsupported frozen model")
        if name in ("scut", "clip") and variant != "float":
            raise ValueError("local frozen graph has no validated quantized variant")
        self.name, self.variant = name, variant
        files = []
        self.projection = None
        if name in ("scut", "clip"):
            path = models / ("beauty_scut_penultimate512.onnx" if name == "scut" else "clip_vitb32_face.onnx")
            files.append({"file": path.name, "sha256": checksum(path)})
            if name == "clip":
                prompts = models / "clip_vitb32_prompts.npz"
                files.append({"file": prompts.name, "sha256": checksum(prompts)})
                with np.load(prompts, allow_pickle=False) as archive:
                    self.projection = archive["visual_projection"].astype(np.float32)
                    self.mean, self.std = archive["mean"].astype(np.float32), archive["std"].astype(np.float32)
                if self.projection.shape != (512, 768) or np.any(self.std <= 0):
                    raise ValueError("invalid CLIP projection contract")
        else:
            manifest = json.loads((downloads / "manifest.json").read_text(encoding="utf-8"))
            specification = manifest["models"][name]
            filename = "model.onnx" if variant == "float" else "model_quantized.onnx"
            path = downloads / name / "onnx" / filename
            for item in specification["files"]:
                if item["file"] in (f"onnx/{filename}", f"onnx/{filename}_data", "preprocessor_config.json", "config.json"):
                    if checksum(downloads / name / item["file"]) != item["sha256"]:
                        raise ValueError("frozen model or external data hash mismatch")
                    files.append({"file": item["file"], "sha256": item["sha256"]})
        preprocessing = {"scut": PREPROCESS_VERSION,
                         "clip": "crop-resize224-cv2-linear-rgb-clip-project-l2-v1",
                         "dinov2-small": "pil-short256-center224-bicubic-rgb-imagenet-cls-v1",
                         "dinov3-vits16": "pil-resize224-bilinear-rgb-imagenet-pooler-v1"}
        self.contract = {"model": name, "variant": variant, "files": files,
                         "preprocessing": preprocessing[name], "feature_dim": 512 if name in ("scut", "clip") else 384,
                         "onnxruntime_version": ort.__version__, "threads": 1}
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        started = time.perf_counter()
        self.session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
        self.load_seconds = time.perf_counter() - started
        self.input_name = self.session.get_inputs()[0].name
        self.output_name = {"dinov2-small": "last_hidden_state", "dinov3-vits16": "pooler_output"}.get(name)

    def preprocess(self, crop_bgr: np.ndarray) -> np.ndarray:
        if self.name == "scut":
            return preprocess_scoring_crop(crop_bgr)
        if self.name == "clip":
            image = cv2.resize(crop_bgr, (224, 224))[:, :, ::-1].astype(np.float32) / 255
            return ((image - self.mean) / self.std).transpose(2, 0, 1)[None].copy()
        return dino_preprocess(crop_bgr, self.name)

    def feature(self, crop_bgr: np.ndarray) -> np.ndarray:
        outputs = [self.output_name] if self.output_name else None
        output = np.asarray(self.session.run(outputs, {self.input_name: self.preprocess(crop_bgr)})[0])
        if self.name == "dinov2-small":
            if output.ndim != 3 or output.shape[0] != 1 or output.shape[2] != 384:
                raise ValueError("invalid DINOv2 token output")
            output = output[:, 0, :]
        values = output.reshape(-1).astype(np.float32)
        if self.projection is not None:
            values = self.projection @ values
            values /= max(float(np.linalg.norm(values)), 1e-12)
        if values.shape != (self.contract["feature_dim"],) or not np.isfinite(values).all():
            raise ValueError("invalid frozen feature output")
        return values
