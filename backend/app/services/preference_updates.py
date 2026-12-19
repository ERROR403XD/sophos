"""冻结候选、一次性新鲜检验与显式发布；不足或失效时保留当前结果。"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (Face, FaceIdentity, FaceScore, FeedbackEvent, Job, KVSetting,
                           PairComparison, PreferenceEvaluationResult, PreferenceEvaluationRun,
                           PreferenceExposure, PreferenceTestUse, PreferenceUpdate, UserRating, utcnow)
from app.services import (jobs, model_files, personalizer, preference_dataset, preference_learning,
                          preference_partitions as partitions, preference_protocol as protocol,
                          preference_release as release, preference_training, scoring_inputs)

TERMINAL = {"ready", "keep_current", "failed", "published"}
ARRAYS = ("w", "b", "x_mean", "x_std", "projection", "base_scale", "like_threshold", "like_temperature")


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _record_digest(record) -> str | None:
    if record is None:
        return None
    return protocol.digest({column.name: getattr(record, column.name) for column in record.__table__.columns})


def _seal_manifest(session: Session, manifest: dict) -> dict:
    result = {key: value for key, value in manifest.items() if key != "hash"}
    states = {}
    for name, samples in manifest["labels"].items():
        states[name] = []
        for sample in samples:
            event = session.get(FeedbackEvent, sample["event_id"]) if sample.get("event_id") else None
            exposure = session.get(PreferenceExposure, sample["exposure_id"]) if sample.get("exposure_id") else None
            states[name].append({"event": _record_digest(event), "exposure": _record_digest(exposure)})
    result["label_states"] = states
    result["hash"] = protocol.digest(result)
    return result


def _manifest_integrity(manifest: dict) -> None:
    if manifest.get("hash") != protocol.digest({key: value for key, value in manifest.items() if key != "hash"}):
        raise ValueError("反馈清单校验失败")


def _validate_manifest(session: Session, manifest: dict) -> set[int]:
    _manifest_integrity(manifest)
    generation = session.get(KVSetting, partitions.GENERATION_KEY, populate_existing=True)
    if generation is None or json.loads(generation.value) != manifest["generation"]:
        raise ValueError("反馈分组协议已改变")
    roots = set()
    for identifier, expected_group in zip(manifest["identity_ids"], manifest["group_ids"], strict=True):
        identity = session.get(FaceIdentity, identifier, populate_existing=True)
        if identity is None:
            raise ValueError("用于更新的面容已不存在")
        group = partitions.assign(session, identifier, generation=manifest["generation"])
        if (group.id != expected_group or group.quarantined or group.role != manifest["role"]
                or (manifest["role"] == "fresh_test" and group.origin != "prospective")):
            raise ValueError("用于更新的面容用途或关联分组已改变")
        roots.add(group.id)
        score = session.scalars(select(FaceScore).where(FaceScore.identity_id == identifier)
                                .execution_options(populate_existing=True)).first()
        face = session.get(Face, identity.rep_face_id, populate_existing=True) if identity.rep_face_id else None
        revision = scoring_inputs.revision(identity, score, face.quality_score if face else None)
        if revision != manifest["input_revisions"][str(identifier)]:
            raise ValueError("用于更新的面容输入已改变")
    for name, samples in manifest["labels"].items():
        for sample, state in zip(samples, manifest["label_states"][name], strict=True):
            event = session.get(FeedbackEvent, sample["event_id"], populate_existing=True) if sample.get("event_id") else None
            exposure = session.get(PreferenceExposure, sample["exposure_id"], populate_existing=True) if sample.get("exposure_id") else None
            if _record_digest(event) != state["event"] or _record_digest(exposure) != state["exposure"]:
                raise ValueError("用于更新的反馈事件或展示记录已改变")
            if event is not None and session.scalar(select(FeedbackEvent.id).where(
                    FeedbackEvent.replaces_event_id == event.id).limit(1)) is not None:
                raise ValueError("用于更新的反馈已撤销")
            if exposure is not None and exposure.undone_at:
                raise ValueError("用于更新的展示回答已撤销")
            if manifest["role"] == "fresh_test" and (exposure is None or exposure.source != "random"
                    or exposure.score_exposure or exposure.role != "fresh_test"):
                raise ValueError("测试反馈不是随机新鲜盲评")
            if "rating_id" in sample:
                rating_type = "score" if name == "scores" else "thumbs"
                rating = session.scalars(select(UserRating).where(
                    UserRating.identity_id == sample["identity_ids"][0],
                    UserRating.rating_type == rating_type).order_by(UserRating.id.desc())
                    .execution_options(populate_existing=True)).first()
                if rating is None or rating.id != sample["rating_id"]:
                    raise ValueError("用于更新的评分已被替换")
                target = ((int(rating.rating_value) - 1) / 9 if name == "scores"
                          else float(rating.rating_value == "up"))
                if target != sample["target"]:
                    raise ValueError("用于更新的评分内容已改变")
            elif "pair_id" in sample:
                pair = session.get(PairComparison, sample["pair_id"], populate_existing=True)
                if pair is None or [pair.winner_identity_id, pair.loser_identity_id] != sample["identity_ids"]:
                    raise ValueError("用于更新的成对比较已改变")
            elif event is None or event.event_type != "tie" or sample["target"] != 0.5:
                raise ValueError("用于更新的平局事件无效")
    return roots


def _consumed_roots(session: Session) -> dict[int, set[int]]:
    return partitions.consumed_roots(session, partitions.group_aliases(session))


def _baseline(session: Session, models_dir: Path, update: PreferenceUpdate) -> dict | None:
    if scoring_inputs.active_publication(session) != (update.baseline_version, update.baseline_run_id):
        raise ValueError("当前发布已改变，需要重新检查更新")
    if update.baseline_version is None:
        if update.baseline_hash is not None:
            raise ValueError("基础分发布指纹无效")
        return None
    model = personalizer._load(models_dir, update.baseline_version)
    if model["model_hash"] != update.baseline_hash:
        raise ValueError("当前模型文件已改变")
    return model


def _candidate(models_dir: Path, update: PreferenceUpdate) -> dict:
    model = personalizer._load(models_dir, update.candidate_version)
    if (model["model_hash"] != update.candidate_hash
            or model["label_schema"] != preference_learning.LABEL_SCHEMA
            or model["training_manifest"] != json.loads(update.training_manifest)):
        raise ValueError("冻结候选的模型或训练清单已改变")
    return model


def _cohort(session: Session, fresh: dict) -> dict:
    consumed = _consumed_roots(session)
    positions = {identifier: index for index, identifier in enumerate(fresh["identity_ids"])}
    labels, selection = release.select_cohort(fresh, set(consumed))
    identifiers = sorted({identifier for sample in labels for identifier in sample["identity_ids"]})
    selected = [positions[identifier] for identifier in identifiers]
    remap = {identifier: index for index, identifier in enumerate(identifiers)}
    batch = {"features": fresh["features"][selected], "identity_ids": identifiers,
             "group_ids": [fresh["group_ids"][index] for index in selected],
             "base_scores": [fresh["base_scores"][index] for index in selected],
             "pairs": np.asarray([[remap[identifier] for identifier in sample["identity_ids"]]
                                  + [sample["target"], 1.0] for sample in labels]).reshape(-1, 4),
             "thumbs": np.empty((0, 3)), "scores": np.empty((0, 3))}
    manifest = {**fresh["manifest"], "identity_ids": identifiers, "group_ids": batch["group_ids"],
                "selection": selection,
                "input_revisions": {str(identifier): fresh["manifest"]["input_revisions"][str(identifier)]
                                    for identifier in identifiers},
                "labels": {"pairs": labels, "thumbs": [], "scores": []}}
    batch["manifest"] = _seal_manifest(session, manifest)
    return batch


def _input_json(batch: dict) -> str:
    return _json({key: value.tolist() if isinstance(value, np.ndarray) else value
                  for key, value in batch.items() if key != "manifest"})


def _frozen_batch(update: PreferenceUpdate) -> dict:
    manifest = json.loads(update.test_manifest)
    _manifest_integrity(manifest)
    payload = json.loads(update.test_input)
    if manifest["batch_hash"] != protocol.digest(payload):
        raise ValueError("冻结测试输入校验失败")
    return preference_learning.validate_batch(payload)


def _finish(session: Session, update: PreferenceUpdate, report: dict) -> None:
    update.status = report["decision"]
    update.report = _json({**json.loads(update.report or "{}"), **report})
    update.completed_at = utcnow()
    session.commit()


def _evaluate(session: Session, models_dir: Path, update: PreferenceUpdate, checkpoint) -> None:
    partitions._lock(session)
    partitions.synchronize_training_boundary(session)
    _baseline(session, models_dir, update)
    candidate = _candidate(models_dir, update)
    _validate_manifest(session, json.loads(update.training_manifest))
    if update.test_input is None:
        prior = session.scalars(select(PreferenceUpdate).where(
            PreferenceUpdate.candidate_hash == update.candidate_hash,
            PreferenceUpdate.test_input.is_not(None), PreferenceUpdate.id != update.id)).first()
        if prior is not None:
            _finish(session, update, {"decision": "keep_current", "reasons": ["candidate_already_tested"],
                                      "previous_update_id": prior.id})
            return
        dataset = preference_dataset.build(session, models_dir)
        incomplete = [reason for reason in ("fresh_test_missing_feature", "fresh_test_missing_identity")
                      if dataset["excluded"].get(reason)]
        if incomplete:
            _finish(session, update, {"decision": "keep_current", "reasons": incomplete})
            return
        batch = _cohort(session, dataset["partitions"]["fresh_test"])
        selection = batch["manifest"]["selection"]
        update.report = _json({**json.loads(update.report or "{}"), "cohort": selection})
        if selection["missing_base_pairs"]:
            _finish(session, update, {"decision": "keep_current", "reasons": ["fresh_test_missing_base"]})
            return
        available = release.eligibility(batch)
        if not available["eligible"]:
            _finish(session, update, {"decision": "keep_current", "policy": release.POLICY, **available})
            return
        # 构建数据集时可能发现新的近邻，消费前重新确认训练和测试的根组边界。
        training = _validate_manifest(session, json.loads(update.training_manifest))
        tested = _validate_manifest(session, batch["manifest"])
        if training & tested or len(tested) != 2 * len(batch["pairs"]):
            raise ValueError("训练与测试组重叠或测试组重复")
        update.test_input = _input_json(batch)
        manifest = batch["manifest"]
        manifest["batch_hash"] = protocol.digest(json.loads(update.test_input))
        manifest["hash"] = protocol.digest({key: value for key, value in manifest.items() if key != "hash"})
        update.test_manifest = _json(manifest)
        for group_id in sorted(set(batch["group_ids"])):
            session.add(PreferenceTestUse(group_id=group_id, update_id=update.id,
                                          candidate_hash=update.candidate_hash))
        update.status = "evaluating"
        session.commit()
    checkpoint()
    partitions._lock(session)
    partitions.synchronize_training_boundary(session)
    baseline = _baseline(session, models_dir, update)
    _validate_evidence(session, update)
    batch = _frozen_batch(update)
    session.commit()
    candidate_scores = np.asarray([scoring_inputs.predict(candidate, values) for values in batch["features"]])
    active_scores = (np.asarray([scoring_inputs.predict(baseline, values) for values in batch["features"]])
                     if baseline is not None else None)
    report = release.evaluate(batch, candidate_scores, active_scores)
    partitions._lock(session)
    _baseline(session, models_dir, update)
    _candidate(models_dir, update)
    _validate_evidence(session, update)
    update.tested_at = utcnow()
    evaluation = PreferenceEvaluationRun(evaluation_version=release.PROTOCOL,
        model_version=update.candidate_version, model_hash=update.candidate_hash,
        pair_cutoff_id=0, input_revision=json.loads(update.test_manifest)["hash"],
        manifest=_json({"update_id": update.id, "gate": report,
                        "training_hash": json.loads(update.training_manifest)["hash"]}),
        status=report["decision"])
    session.add(evaluation)
    session.flush()
    update.evaluation_run_id = evaluation.id
    for experiment, name in (("E0", "candidate"), ("E1", "base"), ("ACTIVE", "active")):
        accuracy = report["accuracy"][name]
        session.add(PreferenceEvaluationResult(run_id=evaluation.id, experiment=experiment,
            status="ready", pair_count=len(batch["pairs"]), correct_count=round(accuracy * len(batch["pairs"])),
            accuracy=accuracy, detail=_json({"release_protocol": release.PROTOCOL})))
    _finish(session, update, report)


def _validate_evidence(session: Session, update: PreferenceUpdate) -> None:
    training = _validate_manifest(session, json.loads(update.training_manifest))
    tested = _validate_manifest(session, json.loads(update.test_manifest))
    if training & tested:
        raise ValueError("训练和测试关联分组重叠")
    consumed = _consumed_roots(session)
    if any(consumed.get(group) != {update.id} for group in tested):
        raise ValueError("新鲜测试分组被重复使用或发生合并")
    uses = list(session.scalars(select(PreferenceTestUse).where(PreferenceTestUse.update_id == update.id)))
    if not uses or any(used.candidate_hash != update.candidate_hash for used in uses):
        raise ValueError("新鲜测试未绑定当前候选")


def run(session: Session, models_dir: Path, update_id: int, *, checkpoint=lambda: None) -> dict:
    update = session.get(PreferenceUpdate, update_id, populate_existing=True)
    if update is None:
        raise LookupError("更新记录不存在")
    if update.status in TERMINAL:
        return detail(session, update)
    try:
        checkpoint()
        if update.candidate_version is None:
            partitions._lock(session)
            dataset = preference_dataset.build(session, models_dir)
            training = dataset["partitions"]["training"]
            update.status = "training"
            update.baseline_version, update.baseline_run_id = scoring_inputs.active_publication(session)
            baseline = personalizer._load(models_dir, update.baseline_version) if update.baseline_version else None
            update.baseline_hash = baseline["model_hash"] if baseline else None
            counts = {name: len(training[name]) for name in preference_learning.TASK_WEIGHTS}
            update.report = _json({"training_counts": counts, "excluded": dataset["excluded"]})
            if sum(counts.values()) < 8:
                _finish(session, update, {"decision": "keep_current", "reasons": ["insufficient_training_feedback"]})
                return detail(session, update)
            manifest = _seal_manifest(session, training["manifest"])
            update.training_manifest = _json(manifest)
            session.commit()
            fitted = preference_training.select_and_fit(training)
            model = fitted["model"]
            partitions._lock(session)
            _baseline(session, models_dir, update)
            _validate_manifest(session, manifest)
            meta = model_files.write_version(models_dir, {**{name: model[name] for name in ARRAYS},
                "training_manifest": _json(manifest)}, {"feature_dim": preference_learning.FEATURE_DIM,
                "feature_schema": personalizer.FEATURE_SCHEMA_ID, "label_schema": preference_learning.LABEL_SCHEMA,
                "output": "linear", "created_at": utcnow(), "training": model["training"],
                "selection": fitted["selection"], "update_id": update.id})
            update.candidate_version = meta["version"]
            update.candidate_hash = personalizer._load(models_dir, meta["version"])["model_hash"]
            update.report = _json({**json.loads(update.report), "selection": fitted["selection"]})
            update.status = "evaluating"
            session.commit()
        checkpoint()
        _evaluate(session, models_dir, update, checkpoint)
    except jobs.JobInterrupted:
        raise
    except Exception as exc:
        session.rollback()
        update = session.get(PreferenceUpdate, update_id, populate_existing=True)
        update.error = str(exc)
        _finish(session, update, {"decision": "failed", "reasons": ["update_evidence_invalid"]})
        raise
    return detail(session, update)


def require_release(session: Session, models_dir: Path, version: str, model_hash: str,
                    evaluation_run_id: int) -> PreferenceUpdate:
    partitions._lock(session)
    if not version or not model_hash or not evaluation_run_id:
        raise ValueError("候选尚未通过发布检验")
    evaluation = session.get(PreferenceEvaluationRun, evaluation_run_id, populate_existing=True)
    if (evaluation is None or evaluation.status != "ready" or evaluation.evaluation_version != release.PROTOCOL
            or evaluation.model_version != version or evaluation.model_hash != model_hash):
        raise ValueError("启用需要通过双基线新鲜测试；旧 E0 评估不构成发布许可")
    evidence = json.loads(evaluation.manifest)
    update = session.get(PreferenceUpdate, evidence.get("update_id"), populate_existing=True)
    if (update is None or update.status != "ready" or update.evaluation_run_id != evaluation.id
            or update.candidate_version != version or update.candidate_hash != model_hash or not update.tested_at):
        raise ValueError("发布检验未绑定当前冻结候选")
    report = json.loads(update.report)
    gate = evidence.get("gate", {})
    if (gate.get("decision") != "ready" or gate.get("policy") != release.POLICY
            or any(report.get(key) != value for key, value in gate.items())
            or evidence.get("training_hash") != json.loads(update.training_manifest)["hash"]
            or evaluation.input_revision != json.loads(update.test_manifest)["hash"]):
        raise ValueError("发布检验证据不完整或协议已变化")
    partitions.synchronize_training_boundary(session)
    baseline = _baseline(session, models_dir, update)
    candidate = _candidate(models_dir, update)
    _validate_evidence(session, update)
    batch = _frozen_batch(update)
    verified = release.evaluate(batch,
        np.asarray([scoring_inputs.predict(candidate, values) for values in batch["features"]]),
        np.asarray([scoring_inputs.predict(baseline, values) for values in batch["features"]]) if baseline else None)
    if verified != gate:
        raise ValueError("发布检验不能由冻结输入复现")
    return update


def submit(session: Session, request_id: str) -> PreferenceUpdate:
    partitions._lock(session)
    existing = session.scalars(select(PreferenceUpdate).where(PreferenceUpdate.request_id == request_id)).first()
    if existing is not None:
        return existing
    active = session.scalar(select(Job.id).where(Job.type == "preference_update",
                                                 Job.status.in_(("queued", "running", "paused"))).limit(1))
    if active is not None:
        raise RuntimeError("已有更新任务，请继续或恢复该任务")
    update = PreferenceUpdate(request_id=request_id, status="queued")
    session.add(update)
    session.flush()
    jobs.submit_job(session, "preference_update", {"update_id": update.id},
                     before_commit=lambda job: setattr(update, "job_id", job.id))
    return update


def apply(session: Session, models_dir: Path, update_id: int) -> Job:
    partitions._lock(session)
    update = session.get(PreferenceUpdate, update_id, populate_existing=True)
    if update is None:
        raise LookupError("更新记录不存在")
    previous = session.get(Job, update.activation_job_id, populate_existing=True) if update.activation_job_id else None
    if previous is not None and previous.status not in ("failed", "cancelled"):
        return previous
    if jobs.has_active_job(session, "activate") or jobs.has_active_job(session, "deactivate"):
        raise RuntimeError("已有发布任务正在进行")
    require_release(session, models_dir, update.candidate_version, update.candidate_hash, update.evaluation_run_id)
    return jobs.submit_job(session, "activate", {"version": update.candidate_version,
        "model_hash": update.candidate_hash, "evaluation_run_id": update.evaluation_run_id},
        before_commit=lambda job: setattr(update, "activation_job_id", job.id))


def detail(session: Session, update: PreferenceUpdate) -> dict:
    job = session.get(Job, update.job_id, populate_existing=True) if update.job_id else None
    activation = session.get(Job, update.activation_job_id, populate_existing=True) if update.activation_job_id else None
    status = update.status
    if status not in TERMINAL and job and job.status in ("paused", "cancelled", "failed"):
        status = job.status
    return {"id": update.id, "status": status, "candidate_version": update.candidate_version,
            "baseline_version": update.baseline_version, "report": json.loads(update.report or "{}"),
            "evaluation_run_id": update.evaluation_run_id, "published_run_id": update.published_run_id,
            "error": update.error, "created_at": update.created_at, "completed_at": update.completed_at,
            "job": jobs.job_detail(job) if job else None,
            "activation_job": jobs.job_detail(activation) if activation else None}
