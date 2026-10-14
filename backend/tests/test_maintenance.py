
from sqlalchemy import text


def test_maybe_vacuum_requires_active_jobs_to_be_idle(db):
    from app.db.models import Job
    from app.services import maintenance

    db.add(Job(type="process", status="running", params="{}"))
    db.commit()
    assert maintenance.maybe_vacuum(db) is False


def test_maybe_vacuum_respects_free_page_thresholds(db, monkeypatch):
    from app.services import maintenance, runtime_settings

    runtime_settings.set_values(db, {
        "db_auto_vacuum_enabled": True,
        "db_free_threshold_mb": 10240,
    })
    db.commit()
    assert maintenance.maybe_vacuum(db) is False


def test_maybe_vacuum_shrinks_significant_free_space(tmp_path):
    from app.config import settings
    from app.db.session import init_engine
    from app.db import session as db_session_mod

    settings.data_dir = tmp_path / "data"
    settings.db_path = settings.data_dir / "test.db"
    init_engine(settings)
    with db_session_mod.SessionLocal() as db:
        _run_vacuum_case(db)


def _run_vacuum_case(db):
    from app.db.models import Job
    from app.services import maintenance, runtime_settings

    db.add(Job(type="process", status="done", params="{}"))
    db.commit()
    path = maintenance._database_path(db)
    page_size = db.execute(text("PRAGMA page_size")).scalar_one()
    page_count = db.execute(text("PRAGMA page_count")).scalar_one()
    target_pages = max(page_count + 2000, 5000)
    db.execute(text(f"PRAGMA max_page_count={target_pages}"))
    db.execute(text("CREATE TABLE maintenance_fill(payload BLOB)"))
    db.execute(text("INSERT INTO maintenance_fill(payload) VALUES (zeroblob(:size))"),
               {"size": page_size * 2000})
    db.commit()
    db.execute(text("DROP TABLE maintenance_fill"))
    db.commit()
    runtime_settings.set_values(db, {
        "db_auto_vacuum_enabled": True,
        "db_free_threshold_mb": 1,
    })
    db.commit()
    db.expunge_all()
    db.close()
    before = path.stat().st_size
    assert maintenance.maybe_vacuum(db) is True
    after = maintenance._stats(path)
    assert after["page_count"] < before / after["page_size"]
    assert after["free_bytes"] == 0
