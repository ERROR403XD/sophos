import json
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from app.services import personalizer


@pytest.fixture()
def frozen(tmp_path, db, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import freeze_preference_snapshot

    models = tmp_path / "source-models" / "personalizer"
    models.mkdir(parents=True)
    np.savez(models / "v1.npz", w=np.zeros(514, dtype=np.float32), b=np.float32(0),
             x_mean=np.zeros(514, dtype=np.float32), x_std=np.ones(514, dtype=np.float32))
    (models / "v1.meta.json").write_text(json.dumps({
        "version": "v1", "feature_schema": personalizer.FEATURE_SCHEMA_ID,
        "label_schema": personalizer.EXPECTED_LABEL_SCHEMA, "output": "linear"}))
    destination = tmp_path / "snapshot"
    manifest = freeze_preference_snapshot.freeze(
        Path(db.bind.url.database), models.parent, "v1", destination)
    return destination, manifest


def test_snapshot_is_standalone_verified_and_does_not_modify_source(frozen, db, tmp_path):
    from evaluate_preference_snapshot import evaluate
    from freeze_preference_snapshot import file_hash

    snapshot, manifest = frozen
    source = Path(db.bind.url.database)
    source_hash = file_hash(source)
    database = snapshot / "sophos.db"
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert manifest["quick_check"] == "ok"
    assert manifest["foreign_key_violations"] == 0
    first = evaluate(snapshot, tmp_path / "first.json")
    second = evaluate(snapshot, tmp_path / "second.json")
    assert first == second
    assert first["metrics"]["personal"]["pairs"] == 0
    assert file_hash(source) == source_hash
    assert file_hash(database) == manifest["database_sha256"]
    assert (database.stat().st_mode & 0o777) == 0o600


def test_snapshot_rejects_modified_database_and_output_overwrite(frozen, tmp_path):
    from evaluate_preference_snapshot import evaluate

    snapshot, _ = frozen
    output = tmp_path / "report.json"
    evaluate(snapshot, output)
    with pytest.raises(FileExistsError):
        evaluate(snapshot, output)
    with sqlite3.connect(snapshot / "sophos.db") as connection:
        connection.execute("CREATE TABLE unexpected (value INTEGER)")
    with pytest.raises(ValueError, match="database hash mismatch"):
        evaluate(snapshot, tmp_path / "invalid.json")


def test_snapshot_rejects_replaced_model_or_live_wal(frozen, tmp_path):
    from evaluate_preference_snapshot import evaluate

    snapshot, _ = frozen
    wal = snapshot / "sophos.db-wal"
    wal.write_bytes(b"pending")
    with pytest.raises(ValueError, match="live WAL"):
        evaluate(snapshot, tmp_path / "invalid.json")
    wal.unlink()
    (snapshot / "models/personalizer/v1.meta.json").write_text("{}")
    with pytest.raises(ValueError, match="model hash mismatch"):
        evaluate(snapshot, tmp_path / "invalid.json")
