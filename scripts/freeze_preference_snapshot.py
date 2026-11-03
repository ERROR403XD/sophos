"""冻结只读数据库与指定偏好模型，供离线算法验证使用。"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def freeze(database: Path, models: Path, version: str, output: Path) -> dict:
    if re.fullmatch(r"v\d+", version) is None:
        raise ValueError("invalid model version")
    database = database.resolve(strict=True)
    model_dir = models.resolve(strict=True) / "personalizer"
    model_paths = [model_dir / f"{version}{suffix}"
                   for suffix in (".npz", ".meta.json")]
    model_bytes = {path.name: path.read_bytes() for path in model_paths}
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    target = output / "sophos.db"
    source = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    try:
        source.execute("PRAGMA query_only=ON")
        source.execute("BEGIN")
        source.execute("SELECT count(*) FROM sqlite_master").fetchone()
        with closing(sqlite3.connect(target)) as destination:
            source.backup(destination, pages=2048)
            destination.execute("PRAGMA journal_mode=DELETE")
            if destination.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("snapshot quick_check failed")
            violations = destination.execute("PRAGMA foreign_key_check").fetchall()
            counts = {table: destination.execute(f'SELECT count(*) FROM "{table}"')
                      .fetchone()[0] for table in (
                          "video", "face", "face_identity", "face_score", "user_rating",
                          "pair_comparison", "blind_annotation_pair", "score_run")}
            pointers = dict(destination.execute(
                "SELECT key, value FROM kv_setting WHERE key IN "
                "('active_pers_model', 'active_score_run_id', 'training_dataset_id')"))
        if any(path.read_bytes() != model_bytes[path.name] for path in model_paths):
            raise ValueError("model changed while freezing database")
        frozen_models = output / "models" / "personalizer"
        frozen_models.mkdir(parents=True, mode=0o700)
        for name, payload in model_bytes.items():
            frozen_path = frozen_models / name
            frozen_path.write_bytes(payload)
            frozen_path.chmod(0o600)
            if frozen_path.read_bytes() != payload:
                raise ValueError("frozen model differs from source")
        target.chmod(0o600)
        manifest = {
            "schema": "preference-snapshot-v1",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "database_sha256": file_hash(target), "counts": counts,
            "pointers": {key: json.loads(value) for key, value in pointers.items()},
            "model_version": version,
            "model_files": {name: hashlib.sha256(payload).hexdigest()
                            for name, payload in model_bytes.items()},
            "quick_check": "ok", "foreign_key_violations": len(violations),
        }
        manifest_path = output / "snapshot.json"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        manifest_path.chmod(0o600)
        if json.loads(manifest_path.read_text(encoding="utf-8")) != manifest:
            raise ValueError("snapshot manifest verification failed")
        return manifest
    finally:
        source.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--models", required=True, type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args()
    print(json.dumps(freeze(arguments.database, arguments.models, arguments.version,
                            arguments.output), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
