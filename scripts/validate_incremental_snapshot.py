"""在冻结生产副本中迁移和补算，核对保留数据与不可变发布快照。"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.migrations import run_migrations
from app.db.models import Base, FaceIdentity, FaceScore, IncrementalIdentityScore, VideoScore
from app.services import incremental_scores, scoring_inputs
from freeze_preference_snapshot import file_hash


def table_hash(connection, table: str, columns="*") -> str:
    digest = hashlib.sha256()
    ordering = "run_id, identity_id" if table == "identity_score_run" else (
        "run_id, video_id" if table == "video_score_run" else "id")
    for row in connection.execute(f'SELECT {columns} FROM "{table}" ORDER BY {ordering}'):
        values = [hashlib.sha256(value).hexdigest() if isinstance(value, bytes) else value for value in row]
        digest.update(json.dumps(values, separators=(",", ":"), ensure_ascii=False).encode() + b"\n")
    return digest.hexdigest()


def validate(snapshot: Path, output: Path) -> dict:
    manifest = json.loads((snapshot / "snapshot.json").read_text(encoding="utf-8"))
    source_path = (snapshot / "sophos.db").resolve(strict=True)
    if file_hash(source_path) != manifest["database_sha256"]:
        raise ValueError("snapshot hash mismatch")
    if Path(str(source_path) + "-wal").exists():
        raise ValueError("snapshot has an unexpected WAL")
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    database = output / "validation.db"
    shutil.copyfile(source_path, database)
    database.chmod(0o600)
    if file_hash(database) != manifest["database_sha256"]:
        raise ValueError("copied database hash mismatch")
    source = sqlite3.connect(source_path.as_uri() + "?mode=ro&immutable=1", uri=True)
    protected = ("face", "face_identity", "user_rating", "pair_comparison", "blind_annotation_pair",
                 "feedback_event", "identity_score_run", "video_score_run")
    columns = {table: ",".join('"' + row[1] + '"' for row in source.execute(f'PRAGMA table_info("{table}")'))
               for table in protected}
    before = {table: table_hash(source, table, columns[table]) for table in protected}
    base_columns = "id,identity_id,base_score,base_model_version"
    before["base_scores"] = table_hash(source, "face_score", base_columns)
    original_scores = {row[0]: (row[1], row[2]) for row in source.execute(
        "SELECT identity_id,personalized_score,pers_model_version FROM face_score WHERE personalized_score IS NOT NULL")}
    settings.db_path = database
    settings.data_dir = output
    settings.models_dir = snapshot / "models"
    engine = create_engine(f"sqlite:///{database}")
    Base.metadata.create_all(engine)
    migrated = run_migrations(engine)
    durations = []
    totals = {name: 0 for name in ("scanned", "ready", "failed", "missing", "stale", "unchanged")}
    with Session(engine, expire_on_commit=False, autoflush=False) as session:
        original_pointer = scoring_inputs.active_publication(session)
        total_identities = session.scalar(select(func.count()).select_from(FaceIdentity))
        while totals["scanned"] < total_identities:
            started = time.perf_counter()
            result = incremental_scores.reconcile_batch(session, snapshot / "models", limit=1000)
            durations.append(time.perf_counter() - started)
            if not result["scanned"]:
                raise ValueError("reconciliation stopped before visiting every identity")
            for name in totals:
                totals[name] += result.get(name, 0)
            print(json.dumps({"scanned": totals["scanned"], "total": total_identities,
                              "ready": totals["ready"], "failed": totals["failed"]}), flush=True)
        counts = dict(session.execute(select(IncrementalIdentityScore.status, func.count())
                                      .group_by(IncrementalIdentityScore.status)).all())
        current_scores = {identity_id: (score, version) for identity_id, score, version in session.execute(
            select(FaceScore.identity_id, FaceScore.personalized_score, FaceScore.pers_model_version))}
        old_scores_preserved = all(current_scores.get(identity_id) == score
                                   for identity_id, score in original_scores.items())
        final_pointer = scoring_inputs.active_publication(session)
        pending_videos = session.scalar(select(func.count()).select_from(VideoScore).where(
            VideoScore.score_model_version.startswith("pending:")))
        mixed_videos = session.scalar(select(func.count()).select_from(VideoScore).where(
            VideoScore.final_score.is_not(None), ~VideoScore.score_model_version.startswith("pers:")))
    engine.dispose()
    current = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    after = {table: table_hash(current, table, columns[table]) for table in protected}
    after["base_scores"] = table_hash(current, "face_score", base_columns)
    report = {"migrated_columns": migrated, "totals": totals, "incremental_status_counts": counts,
              "protected_tables_preserved": {table: before[table] == after[table] for table in before},
              "old_personal_scores_preserved": old_scores_preserved,
              "original_personal_score_count": len(original_scores),
              "active_pointer_preserved": original_pointer == final_pointer,
              "pending_videos": pending_videos, "mixed_scale_videos": mixed_videos,
              "quick_check": current.execute("PRAGMA quick_check").fetchone()[0],
              "foreign_key_violations": len(current.execute("PRAGMA foreign_key_check").fetchall()),
              "batch_seconds": {"total": sum(durations), "max": max(durations),
                                "mean": sum(durations) / len(durations)},
              "snapshot_sha256": file_hash(source_path)}
    current.close()
    source.close()
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if (not all(report["protected_tables_preserved"].values()) or not old_scores_preserved
            or not report["active_pointer_preserved"] or mixed_videos or totals["failed"]
            or totals["stale"] or report["quick_check"] != "ok" or report["foreign_key_violations"]
            or report["snapshot_sha256"] != manifest["database_sha256"]):
        raise ValueError("isolated validation failed; see report.json")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    print(json.dumps(validate(arguments.snapshot, arguments.output), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
