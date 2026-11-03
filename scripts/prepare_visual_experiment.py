"""从冻结清单重建有限观察；只读源视频，不冒充历史评分原始像素。"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.services import scoring_crops
from app.services.scorer import CROP_VERSION, scoring_crop
from freeze_preference_snapshot import file_hash


def write_json(path: Path, value: dict) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    if json.loads(path.read_text(encoding="utf-8")) != value:
        raise ValueError("visual experiment artifact verification failed")


def prepare(snapshot: Path, baseline_path: Path, media: Path, output: Path) -> dict:
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    database = snapshot / "sophos.db"
    if file_hash(database) != baseline["snapshot"]["database_sha256"]:
        raise ValueError("frozen database hash mismatch")
    if scoring_crops.digest({key: value for key, value in baseline.items() if key != "report_hash"}) != baseline["report_hash"]:
        raise ValueError("baseline report hash mismatch")
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    (output / "crops").mkdir(mode=0o700)
    identifiers = sorted(map(int, baseline["splits"]["group_assignments"]))
    multi_ids = set(baseline["splits"]["partitions"]["training"]["identity_ids"])
    multi_ids.update(baseline["splits"]["partitions"]["validation"]["identity_ids"])
    for pair in sorted(baseline["predictions"], key=lambda item: item["pair_id"])[:60]:
        multi_ids.update((pair["left"], pair["right"]))
    private_sources = {}
    observations = []
    missing = []
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro&immutable=1", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        for identifier in identifiers:
            row = connection.execute("""SELECT i.id AS identity_id, i.rep_face_id, i.video_id,
                v.path, v.size_bytes, v.mtime, f.* FROM face_identity i
                JOIN video v ON v.id=i.video_id JOIN face f ON f.id=i.rep_face_id
                WHERE i.id=?""", (identifier,)).fetchone()
            if row is None:
                missing.append({"identity_id": identifier, "reason": "representative_object_missing"})
                continue
            selected = [dict(row)]
            if identifier in multi_ids:
                extras = connection.execute("""SELECT * FROM face WHERE identity_id=? AND id!=?
                    AND quality_score>=0.35 AND pose_class IN ('frontal','near')
                    AND (occlusion_score IS NULL OR occlusion_score<=0.5)
                    ORDER BY quality_score DESC, id""", (identifier, row["rep_face_id"])).fetchall()
                for candidate in extras:
                    if candidate["timestamp_sec"] is None or any(
                            abs(candidate["timestamp_sec"] - existing["timestamp_sec"]) < .5 for existing in selected):
                        continue
                    selected.append(dict(candidate))
                    if len(selected) == 3:
                        break
            path = Path(row["path"])
            if path.parts[1:2] not in (("PORN",), ("PORN_collection",)):
                missing.append({"identity_id": identifier, "reason": "source_outside_allowed_media"})
                continue
            local = (media / str(path).lstrip("/")).resolve()
            if not local.is_relative_to(media.resolve()):
                raise ValueError("source outside read-only media root")
            for index, face in enumerate(selected):
                observation = {"identity_id": identifier, "face_id": face["id"], "video_id": row["video_id"],
                    "representative": index == 0, "timestamp_sec": face["timestamp_sec"],
                    "bbox": [face[key] for key in ("bbox_x1", "bbox_y1", "bbox_x2", "bbox_y2")],
                    "quality_score": face["quality_score"], "pose_class": face["pose_class"],
                    "source_size_bytes": row["size_bytes"], "source_mtime": row["mtime"],
                    "source_kind": "reconstructed-timestamp-ffmpeg-png-v1", "crop_version": CROP_VERSION}
                observation["observation_id"] = scoring_crops.digest(observation)
                private_sources[observation["observation_id"]] = local
                observations.append(observation)
    plan = {"protocol": "frozen-visual-observations-v1", "baseline_report_hash": baseline["report_hash"],
        "database_sha256": baseline["snapshot"]["database_sha256"], "identity_ids": identifiers,
        "t5_identity_ids": sorted(multi_ids), "observations": observations, "missing": missing,
        "historical_original_pixels_reproduced": False,
        "reconstruction_difference": "accurate seek at recorded approximate timestamp; PNG instead of historical fps-filter JPEG",
        "t5_selection": "all training and validation objects plus endpoints of first 60 historical pairs by ID; at most 3 observations"}
    plan["hash"] = scoring_crops.digest(plan)
    write_json(output / "plan.json", plan)

    def extract(observation):
        started = time.perf_counter()
        source = private_sources[observation["observation_id"]]
        result = dict(observation)
        try:
            before = source.stat()
            if before.st_size != observation["source_size_bytes"] or abs(before.st_mtime - observation["source_mtime"]) >= .01:
                raise ValueError("source_revision_changed")
            command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "1",
                       "-ss", str(observation["timestamp_sec"]), "-i", str(source),
                       "-frames:v", "1", "-threads", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"]
            process = subprocess.run(command, capture_output=True, timeout=45)
            if process.returncode:
                raise ValueError("decoder_failed")
            frame = cv2.imdecode(np.frombuffer(process.stdout, dtype=np.uint8), cv2.IMREAD_COLOR)
            if frame is None:
                raise ValueError("decoder_empty_frame")
            pixels, region = scoring_crop(frame, tuple(observation["bbox"]))
            ok, encoded = cv2.imencode(".png", pixels)
            if not ok:
                raise ValueError("crop_encode_failed")
            data = encoded.tobytes()
            loaded = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
            if not np.array_equal(loaded, pixels):
                raise ValueError("crop_lossless_mismatch")
            after = source.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError("source_changed_during_decode")
            destination = output / "crops" / f"{observation['observation_id']}.png"
            with destination.open("xb") as stream:
                stream.write(data)
            checksum = hashlib.sha256(data).hexdigest()
            if file_hash(destination) != checksum:
                raise ValueError("crop_write_hash_mismatch")
            result.update(status="ready", file_hash=checksum, pixel_hash=scoring_crops.pixel_hash(pixels),
                          shape=list(pixels.shape), region=list(region), frame_shape=list(frame.shape))
        except (OSError, ValueError, TypeError, subprocess.TimeoutExpired) as error:
            result.update(status="missing", reason=(str(error) if isinstance(error, ValueError) else type(error).__name__))
        result["seconds"] = time.perf_counter() - started
        return result

    results = []
    with ThreadPoolExecutor(max_workers=2) as executor:
        for result in executor.map(extract, observations):
            results.append(result)
            if len(results) % 50 == 0:
                print(json.dumps({"stage": "reconstruct", "done": len(results), "total": len(observations),
                                  "ready": sum(item["status"] == "ready" for item in results)}), flush=True)
    report = {"plan_hash": plan["hash"], "observations": results, "missing_objects": missing,
              "counts": dict(Counter(item["status"] for item in results)),
              "production_state_modified": False, "historical_original_pixels_reproduced": False}
    report["hash"] = scoring_crops.digest(report)
    write_json(output / "observations.json", report)
    return {"counts": report["counts"], "missing_objects": len(missing), "report_hash": report["hash"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--media", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args()
    print(json.dumps(prepare(arguments.snapshot, arguments.baseline, arguments.media, arguments.output)))
