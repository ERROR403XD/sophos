"""验证冻结快照的哈希并导出偏好数值基线，不访问线上数据库或图像。"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.services import personalizer, preference_protocol
from freeze_preference_snapshot import file_hash


def evaluate(snapshot: Path, output: Path) -> dict:
    manifest = json.loads((snapshot / "snapshot.json").read_text(encoding="utf-8"))
    database = (snapshot / "sophos.db").resolve(strict=True)
    if Path(str(database) + "-wal").exists():
        raise ValueError("snapshot must not have a live WAL")
    if file_hash(database) != manifest["database_sha256"]:
        raise ValueError("snapshot database hash mismatch")
    for name, expected in manifest["model_files"].items():
        if Path(name).name != name:
            raise ValueError("invalid model filename in manifest")
        if file_hash(snapshot / "models" / "personalizer" / name) != expected:
            raise ValueError("snapshot model hash mismatch")
    model = personalizer._load(snapshot / "models", manifest["model_version"])
    connection = sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        report = preference_protocol.audit_snapshot(connection, model)
    finally:
        connection.close()
    report["snapshot"] = manifest
    report["report_hash"] = preference_protocol.digest(
        {key: value for key, value in report.items() if key != "report_hash"})
    with output.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    output.chmod(0o600)
    if json.loads(output.read_text(encoding="utf-8")) != report:
        raise ValueError("written report does not match computed report")
    return {"metrics": report["metrics"], "comparison": report["comparison"],
            "report_hash": report["report_hash"], "input_revision": report["input_revision"],
            "splits": {key: {field: len(values) for field, values in partition.items()}
                       for key, partition in report["splits"]["partitions"].items()},
            "fresh_test": report["splits"]["fresh_test"]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args()
    print(json.dumps(evaluate(arguments.snapshot, arguments.output), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
