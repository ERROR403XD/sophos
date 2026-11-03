"""在冻结副本验证历史分组一致、旧训练留出和受保护成果不变。"""
from __future__ import annotations

import argparse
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
from app.db.models import Base, FaceIdentity, PreferenceGroup, PreferenceObservation, PreferenceVideoGroup
from app.services import personalizer, preference_partitions, scoring_inputs
from freeze_preference_snapshot import file_hash
from validate_incremental_snapshot import table_hash


def validate(snapshot: Path, baseline: Path, output: Path) -> dict:
    manifest = json.loads((snapshot / "snapshot.json").read_text(encoding="utf-8"))
    expected = json.loads(baseline.read_text(encoding="utf-8"))["splits"]
    source_path = (snapshot / "sophos.db").resolve(strict=True)
    if file_hash(source_path) != manifest["database_sha256"] or Path(str(source_path) + "-wal").exists():
        raise ValueError("invalid frozen snapshot")
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    database = output / "validation.db"
    shutil.copyfile(source_path, database)
    database.chmod(0o600)
    if file_hash(database) != manifest["database_sha256"]:
        raise ValueError("copied database hash mismatch")
    source = sqlite3.connect(source_path.as_uri() + "?mode=ro&immutable=1", uri=True)
    protected = ("face", "face_identity", "face_score", "user_rating", "pair_comparison",
                 "blind_annotation_pair", "feedback_event", "identity_score_run", "video_score_run")
    columns = {table: ",".join('"' + row[1] + '"' for row in source.execute(f'PRAGMA table_info("{table}")'))
               for table in protected}
    before = {table: table_hash(source, table, columns[table]) for table in protected}
    settings.db_path = database
    settings.data_dir = output
    settings.models_dir = snapshot / "models"
    engine = create_engine(f"sqlite:///{database}")
    Base.metadata.create_all(engine)
    migrated = run_migrations(engine)
    started = time.perf_counter()
    with Session(engine, expire_on_commit=False, autoflush=False) as session:
        pointer = scoring_inputs.active_publication(session)
        generation = preference_partitions.initialize(session, settings.final_models_dir())
        session.commit()
        initialization_seconds = time.perf_counter() - started
        mismatches = []
        for identity_id, assignment in expected["group_assignments"].items():
            group = preference_partitions.assign(session, int(identity_id))
            if group.role != assignment["split"] or group.quarantined:
                mismatches.append(int(identity_id))
        started = time.perf_counter()
        training = personalizer.build_training_set(session)
        session.commit()
        training_seconds = time.perf_counter() - started
        actual = training["training_manifest"]
        expected_train = expected["partitions"]["training"]
        original_boundary_matches = {
            "score_rating_ids": sorted(actual["rating_ids"]) == expected_train["score_rating_ids"],
            "pair_ids": sorted(actual["pair_ids"]) == expected_train["pair_ids"],
        }
        excluded_videos = preference_partitions.excluded_video_ids(session)
        training_video_ids = set(session.scalars(select(FaceIdentity.video_id).where(
            FaceIdentity.id.in_(actual["identity_ids"]))))
        statuses = [dict(role=role, origin=origin, quarantined=quarantined, groups=count)
                    for role, origin, quarantined, count in session.execute(select(
                        PreferenceGroup.role, PreferenceGroup.origin, PreferenceGroup.quarantined,
                        func.count()).where(PreferenceGroup.parent_id.is_(None)).group_by(
                            PreferenceGroup.role, PreferenceGroup.origin, PreferenceGroup.quarantined))]
        report = {"generation": generation, "migrated_columns_and_indexes": migrated,
                  "historical_assignment_mismatches": mismatches,
                  "historical_training_boundary_matches": original_boundary_matches,
                  "train_counts": {key: len(actual[key]) for key in ("identity_ids", "rating_ids", "pair_ids")},
                  "groups": statuses, "bound_videos": session.scalar(select(func.count()).select_from(PreferenceVideoGroup)),
                  "observations": session.scalar(select(func.count()).select_from(PreferenceObservation)),
                  "training_reserved_video_overlap": len(training_video_ids & excluded_videos),
                  "active_pointer_preserved": pointer == scoring_inputs.active_publication(session),
                  "seconds": {"initialization": initialization_seconds, "training_set": training_seconds}}
    engine.dispose()
    current = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    report.update({
        "protected_tables_preserved": {table: before[table] == table_hash(current, table, columns[table])
                                       for table in protected},
        "quick_check": current.execute("PRAGMA quick_check").fetchone()[0],
        "foreign_key_violations": len(current.execute("PRAGMA foreign_key_check").fetchall()),
        "snapshot_sha256": file_hash(source_path),
    })
    current.close()
    source.close()
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if (mismatches or not all(original_boundary_matches.values()) or report["training_reserved_video_overlap"]
            or not all(report["protected_tables_preserved"].values()) or not report["active_pointer_preserved"]
            or report["quick_check"] != "ok" or report["foreign_key_violations"]
            or report["snapshot_sha256"] != manifest["database_sha256"]):
        raise ValueError("partition validation failed; see report.json")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    print(json.dumps(validate(arguments.snapshot, arguments.baseline, arguments.output), ensure_ascii=False, indent=2))
