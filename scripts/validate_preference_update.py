"""冻结副本上运行完整更新任务，校验旧成果、模型及发布指针不变。"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config import settings
from app.db.migrations import run_migrations
from app.db.models import Base, Job, PreferenceTestUse, PreferenceUpdate
from app.services import personalizer, pipeline, preference_updates, scoring_inputs
from freeze_preference_snapshot import file_hash
from validate_incremental_snapshot import table_hash


def validate(snapshot: Path, output: Path) -> dict:
    frozen = json.loads((snapshot / "snapshot.json").read_text(encoding="utf-8"))
    source_path = (snapshot / "sophos.db").resolve(strict=True)
    if file_hash(source_path) != frozen["database_sha256"] or Path(str(source_path) + "-wal").exists():
        raise ValueError("invalid frozen snapshot")
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    database = output / "validation.db"
    shutil.copyfile(source_path, database)
    database.chmod(0o600)
    if file_hash(database) != frozen["database_sha256"]:
        raise ValueError("copied database hash mismatch")
    shutil.copytree(snapshot / "models", output / "models")
    models_before = {str(path.relative_to(snapshot / "models")): file_hash(path)
                     for path in (snapshot / "models").rglob("*") if path.is_file()}
    source = sqlite3.connect(source_path.as_uri() + "?mode=ro&immutable=1", uri=True)
    protected = ("face", "face_identity", "face_score", "user_rating", "pair_comparison",
                 "blind_annotation_pair", "feedback_event", "identity_score_run", "video_score_run")
    columns = {table: ",".join('"' + row[1] + '"' for row in source.execute(f'PRAGMA table_info("{table}")'))
               for table in protected}
    before = {table: table_hash(source, table, columns[table]) for table in protected}
    settings.db_path = database
    settings.data_dir = output
    settings.models_dir = output / "models"
    engine = create_engine(f"sqlite:///{database}")
    Base.metadata.create_all(engine)
    migrated = run_migrations(engine)
    print(json.dumps({"stage": "running_update", "migrations": migrated}), flush=True)
    started = time.perf_counter()
    with Session(engine, expire_on_commit=False, autoflush=False) as session:
        pointer = scoring_inputs.active_publication(session)
        update = preference_updates.submit(session, "frozen-update-validation-v1")
        job = session.get(Job, update.job_id)
        job.status = "running"
        session.commit()
        pipeline.preference_update_handler(session, job, json.loads(job.params))
        job.status = "done"
        session.commit()
        session.refresh(update)
        elapsed = time.perf_counter() - started
        repeated = preference_updates.submit(session, "frozen-update-validation-v1")
        report = {"update": preference_updates.detail(session, update), "seconds": elapsed,
                  "request_retry_is_idempotent": repeated.id == update.id,
                  "candidate_sha256": update.candidate_hash,
                  "candidate_schema": personalizer._load(output / "models", update.candidate_version)["label_schema"],
                  "training_labels": json.loads(update.training_manifest)["labels"],
                  "fresh_groups_consumed": session.query(PreferenceTestUse).count(),
                  "active_pointer_before": pointer,
                  "active_pointer_after": scoring_inputs.active_publication(session),
                  "active_pointer_preserved": pointer == scoring_inputs.active_publication(session),
                  "candidate_only": update.published_run_id is None,
                  "new_update_records": session.query(PreferenceUpdate).count(),
                  "migrated_columns_and_indexes": migrated}
    engine.dispose()
    current = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    report.update({"protected_tables_preserved": {
        table: before[table] == table_hash(current, table, columns[table]) for table in protected},
        "quick_check": current.execute("PRAGMA quick_check").fetchone()[0],
        "foreign_key_violations": len(current.execute("PRAGMA foreign_key_check").fetchall()),
        "snapshot_sha256": file_hash(source_path),
        "existing_models_preserved": all(file_hash(output / "models" / name) == checksum
                                          for name, checksum in models_before.items()),
        "frozen_models_preserved": all(file_hash(snapshot / "models" / name) == checksum
                                        for name, checksum in models_before.items())})
    current.close()
    source.close()
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                                       encoding="utf-8")
    if (not all(report["protected_tables_preserved"].values()) or not report["active_pointer_preserved"]
            or not report["existing_models_preserved"] or not report["frozen_models_preserved"]
            or report["quick_check"] != "ok" or report["foreign_key_violations"]
            or not report["request_retry_is_idempotent"] or report["fresh_groups_consumed"]
            or report["update"]["status"] != "keep_current" or not report["candidate_only"]
            or report["snapshot_sha256"] != frozen["database_sha256"]):
        raise ValueError("update validation failed; see report.json")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    result = validate(arguments.snapshot, arguments.output)
    print(json.dumps({key: value for key, value in result.items() if key not in ("update", "training_labels")},
                     ensure_ascii=False, indent=2))
