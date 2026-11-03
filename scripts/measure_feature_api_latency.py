"""有界探测生产只读接口；仅保存状态码与延迟，不保存响应中的媒体信息。"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import statistics
import time
import urllib.error
import urllib.request


def measure(base_url: str, output: Path, features: Path | None) -> None:
    rows = []
    counts = defaultdict(int)
    started = time.monotonic()
    while time.monotonic() - started < (1800 if features else 60):
        phase = "baseline"
        if features is not None:
            if (features / "complete.json").exists():
                break
            try:
                current = json.loads((features / "stage.json").read_text(encoding="utf-8"))
                phase = current["model"] + "-" + current["variant"]
            except (FileNotFoundError, json.JSONDecodeError):
                time.sleep(1)
                continue
        if counts[phase] >= (30 if features else 20):
            if features is None:
                break
            time.sleep(1)
            continue
        for endpoint in ("/api/health", "/api/videos?page_size=1&sort=id"):
            tick = time.perf_counter()
            try:
                with urllib.request.urlopen(base_url.rstrip("/") + endpoint, timeout=5) as response:
                    status = response.status
                    response.read()
            except urllib.error.HTTPError as error:
                status = error.code
            except (urllib.error.URLError, TimeoutError):
                status = None
            rows.append({"phase": phase, "endpoint": endpoint, "status": status,
                         "seconds": time.perf_counter() - tick})
        counts[phase] += 1
        time.sleep(2 if features else .5)
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["phase"], row["endpoint"]].append(row)
    summary = []
    for (phase, endpoint), values in grouped.items():
        latency = sorted(row["seconds"] for row in values)
        summary.append({"phase": phase, "endpoint": endpoint, "requests": len(values),
                        "failures": sum(row["status"] != 200 for row in values),
                        "p50_seconds": statistics.median(latency),
                        "p95_seconds": latency[min(len(latency) - 1, int(.95 * len(latency)))]})
    report = {"protocol": "bounded-read-only-api-probe-v1", "rows": rows, "summary": summary,
              "concurrent": features is not None,
              "completed": features is None or (features / "complete.json").exists(),
              "causal_performance_claim": False,
              "limitation": "observational host experiment; background production jobs may confound latency"}
    with output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
    if json.loads(output.read_text(encoding="utf-8")) != report:
        raise ValueError("latency report verification failed")
    print(json.dumps({"summary": summary, "completed": report["completed"]}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--features", type=Path)
    arguments = parser.parse_args()
    measure(arguments.base_url, arguments.output, arguments.features)
