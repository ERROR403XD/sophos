def test_activation_requires_exact_evaluation_run(client, db, tmp_path):
    from app.config import settings
    from app.db.models import PreferenceEvaluationRun
    from app.services import personalizer, preference_evaluations

    settings.models_dir = tmp_path
    (tmp_path / "personalizer").mkdir()

    stale = PreferenceEvaluationRun(
        evaluation_version="test", model_version="v1", model_hash="0" * 64,
        pair_cutoff_id=0, input_revision="test", manifest="{}", status="ready")
    db.add(stale)
    db.commit()

    model_path = tmp_path / "personalizer" / "v1.npz"
    model_path.write_bytes(b"stub")
    assert client.post("/api/train/activate/v1").status_code == 422
    assert client.post("/api/train/activate/v1", json={
        "evaluation_run_id": stale.id}).status_code == 409
