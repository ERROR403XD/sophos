"""对固定评分观察执行冻结图；每个模型独立进程记录数值和CPU成本。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import resource
import subprocess
import sys
import time

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.services.frozen_features import FrozenFeatureModel, checksum
from app.services.scoring_crops import digest, pixel_hash
from prepare_visual_experiment import write_json


def extract(inputs: Path, models: Path, downloads: Path, output: Path, name: str, variant: str) -> dict:
    source = json.loads((inputs / "observations.json").read_text(encoding="utf-8"))
    if digest({key: value for key, value in source.items() if key != "hash"}) != source["hash"]:
        raise ValueError("visual observations manifest hash mismatch")
    model = FrozenFeatureModel(name, models, downloads, variant)
    observations = [item for item in source["observations"] if item["status"] == "ready"]
    features, elapsed, decode_times, missing, identifiers = [], [], [], [], []
    started = time.perf_counter()
    for observation in observations:
        try:
            decode_started = time.perf_counter()
            path = inputs / "crops" / f"{observation['observation_id']}.png"
            if checksum(path) != observation["file_hash"]:
                raise ValueError("crop file hash mismatch")
            crop = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
            if crop is None or pixel_hash(crop) != observation["pixel_hash"]:
                raise ValueError("crop pixels mismatch")
            decode_times.append(time.perf_counter() - decode_started)
            tick = time.perf_counter()
            values = model.feature(crop)
            elapsed.append(time.perf_counter() - tick)
            features.append(values)
            identifiers.append(observation["observation_id"])
        except (OSError, ValueError) as error:
            missing.append({"observation_id": observation["observation_id"], "reason": str(error)})
        if (len(identifiers) + len(missing)) % 100 == 0:
            print(json.dumps({"model": name, "variant": variant, "done": len(identifiers) + len(missing),
                              "total": len(observations)}), flush=True)
    duration = time.perf_counter() - started
    stem = f"{name}-{variant}"
    feature_path = output / f"{stem}.npz"
    with feature_path.open("xb") as stream:
        np.savez_compressed(stream, observation_ids=np.asarray(identifiers), features=np.stack(features))
    with np.load(feature_path, allow_pickle=False) as archive:
        np.testing.assert_array_equal(archive["features"], np.stack(features))
    report = {"contract": model.contract, "observations_hash": source["hash"],
        "feature_file_sha256": checksum(feature_path), "expected": len(observations), "ready": len(features),
        "missing": missing, "cold_load_seconds": model.load_seconds,
        "inference_seconds": {"first": elapsed[0], "p50": float(np.median(elapsed[1:])),
                              "p95": float(np.quantile(elapsed[1:], .95)), "total": sum(elapsed)},
        "decode_seconds": {"p50": float(np.median(decode_times)), "p95": float(np.quantile(decode_times, .95)),
                           "total": sum(decode_times)},
        "throughput_per_second_including_decode": len(features) / duration, "wall_seconds": duration,
        "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
    report["hash"] = digest(report)
    write_json(output / f"{stem}.json", report)
    return report


def run_all(arguments):
    arguments.output.mkdir(parents=True, exist_ok=False)
    for name, variant in (("scut", "float"), ("clip", "float"), ("dinov2-small", "float"),
                          ("dinov2-small", "quantized"), ("dinov3-vits16", "float"), ("dinov3-vits16", "quantized")):
        stage = arguments.output / "stage.json"
        stage.write_text(json.dumps({"model": name, "variant": variant}), encoding="utf-8")
        command = [sys.executable, __file__, "--inputs", str(arguments.inputs), "--models", str(arguments.models),
                   "--downloads", str(arguments.downloads), "--output", str(arguments.output),
                   "--model", name, "--variant", variant]
        subprocess.run(command, check=True)
    write_json(arguments.output / "complete.json", {"status": "complete"})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", required=True, type=Path)
    parser.add_argument("--models", required=True, type=Path)
    parser.add_argument("--downloads", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--model")
    parser.add_argument("--variant", default="float")
    arguments = parser.parse_args()
    if arguments.model:
        print(json.dumps(extract(arguments.inputs, arguments.models, arguments.downloads,
                                 arguments.output, arguments.model, arguments.variant)))
    else:
        run_all(arguments)
