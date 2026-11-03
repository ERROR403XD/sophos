"""在禁网环境用合成张量检查冻结 ONNX 的输入输出和量化差异；不是偏好效果评估。"""
from __future__ import annotations

import argparse
import hashlib
import json
import resource
import subprocess
import sys
import time
from pathlib import Path


def probe(models: Path, name: str, variant: str) -> dict:
    import numpy as np
    import onnxruntime as ort

    filename = "model.onnx" if variant == "float" else "model_quantized.onnx"
    path = models / name / "onnx" / filename
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    started = time.perf_counter()
    session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
    load_seconds = time.perf_counter() - started
    inputs = session.get_inputs()
    if len(inputs) != 1 or inputs[0].type != "tensor(float)":
        raise ValueError("unsupported frozen model input contract")
    output_names = [output.name for output in session.get_outputs()]
    output_name = "pooler_output" if "pooler_output" in output_names else "last_hidden_state"
    if output_name not in output_names:
        raise ValueError("frozen model has no image representation")
    generator = np.random.default_rng(20261023)
    features, latencies = [], []
    for index in range(3):
        values = generator.normal(0, 0.5, (1, 3, 224, 224)).astype(np.float32)
        values[:, :, 40:180, 60:160] += index * 0.25
        started = time.perf_counter()
        output = np.asarray(session.run([output_name], {inputs[0].name: values})[0])
        if output_name == "last_hidden_state":
            if output.ndim != 3 or output.shape[0] != 1 or output.shape[2] != 384:
                raise ValueError("invalid frozen token representation")
            output = output[:, 0, :]
        latencies.append(time.perf_counter() - started)
        if output.shape != (1, 384) or not np.isfinite(output).all() or not np.linalg.norm(output):
            raise ValueError("invalid pooled frozen feature")
        features.append(output[0].tolist())
    return {"model": name, "variant": variant, "graph_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "onnxruntime_version": ort.__version__, "inputs": [{"name": item.name, "shape": item.shape, "type": item.type} for item in inputs],
            "outputs": output_names, "feature_readout": output_name if output_name == "pooler_output" else "last_hidden_state[:,0,:]",
            "features": features, "load_seconds": load_seconds,
            "inference_seconds": latencies, "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "threads": 1, "synthetic_only": True}


def check(models: Path, output: Path) -> dict:
    import numpy as np

    manifest = json.loads((models / "manifest.json").read_text(encoding="utf-8"))
    for name, specification in manifest["models"].items():
        for item in specification["files"]:
            path = models / name / item["file"]
            if hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
                raise ValueError("frozen model manifest hash mismatch")
    output.mkdir(parents=True, exist_ok=False)
    reports = []
    for name in manifest["models"]:
        for variant in ("float", "quantized"):
            result = subprocess.run([sys.executable, __file__, "--models", str(models),
                                     "--model", name, "--variant", variant], capture_output=True, text=True)
            if result.returncode:
                (output / f"{name}-{variant}-failure.txt").write_text(result.stderr, encoding="utf-8")
                raise RuntimeError(f"model execution failed: {name}/{variant}")
            report = json.loads(result.stdout)
            reports.append(report)
            print(json.dumps({key: value for key, value in report.items() if key != "features"}), flush=True)
    comparisons = {}
    for name in manifest["models"]:
        reference, quantized = [np.asarray(report["features"]) for report in reports if report["model"] == name]
        similarities = np.sum(reference * quantized, axis=1) / (np.linalg.norm(reference, axis=1) * np.linalg.norm(quantized, axis=1))
        comparisons[name] = {"cosine_per_synthetic_input": similarities.tolist(),
                             "max_absolute_difference": float(np.max(np.abs(reference - quantized)))}
    report = {"protocol": "frozen-feature-synthetic-smoke-v1", "seed": 20261023,
              "reports": reports, "quantization_comparisons": comparisons,
              "local_preference_gain_proven": False, "production_concurrency_measured": False,
              "crop_preprocessing_parity_proven": False}
    path = output / "report.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    if json.loads(path.read_text(encoding="utf-8")) != report:
        raise ValueError("probe report verification failed")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--model", choices=("dinov2-small", "dinov3-vits16"))
    parser.add_argument("--variant", choices=("float", "quantized"), default="float")
    arguments = parser.parse_args()
    if arguments.model:
        print(json.dumps(probe(arguments.models, arguments.model, arguments.variant), allow_nan=False))
    elif arguments.output:
        check(arguments.models, arguments.output)
    else:
        parser.error("either --model or --output is required")
