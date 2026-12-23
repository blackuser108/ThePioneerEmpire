"""Offline rehearsal of the pre-pack checklist (plan E5, section 7.1).

Mirrors the kit's own pack checks on a synthetic job tree so the checklist is
readable and testable without jobs, the kit or the grader. Feed it a fixture
directory shaped like a Harbor job: config.json, result.json (job), one
directory per trial with config.json, result.json, agent/trajectory.json.
"""
from __future__ import annotations

import json
from pathlib import Path

MAX_ZIP_BYTES = 200 * 10**6  # portal limit, same as the kit's MAX_ZIP_BYTES


def _read_json(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _trial_task(trial: Path) -> str | None:
    res = _read_json(trial / "result.json")
    task = res.get("task_name") if res else None
    return task.split("/")[-1] if isinstance(task, str) and task else None


def check_job(job: Path, expected_tasks, checksums=None, harness_sha=None):
    """Return (errors, warnings). Errors block pack; warnings mean zero-score trials."""
    errors, warnings = [], []
    if not (job / "config.json").is_file():
        return [f"{job.name}: missing job config.json"], warnings
    job_id = (_read_json(job / "result.json") or {}).get("id")
    if not job_id:
        errors.append(f"{job.name}: missing or broken job result.json")
    if harness_sha:
        recorded = (_read_json(job / "result.json") or {}).get("harness_version")
        if recorded != harness_sha:
            errors.append(f"{job.name}: harness_version {recorded!r} != recorded SHA {harness_sha!r}")
    trials = {}
    for trial in sorted(p for p in job.iterdir() if p.is_dir()):
        task = _trial_task(trial)
        if task is None:
            trials.setdefault(trial.name.rpartition("__")[0] or trial.name,
                              []).append(trial.name)
            warnings.append(f"{trial.name}: missing or broken result.json")
            continue
        trials.setdefault(task, []).append(trial.name)
        res = _read_json(trial / "result.json") or {}
        if checksums is not None and checksums.get(task) != res.get("task_checksum"):
            warnings.append(f"{trial.name}: task_checksum differs from released kit")
        if job_id and (_read_json(trial / "config.json") or {}).get("job_id") != job_id:
            warnings.append(f"{trial.name}: job_id differs from the job (foreign trial)")
        trajectory = trial / "agent" / "trajectory.json"
        if not trajectory.is_file() or not trajectory.read_bytes().strip():
            warnings.append(f"{trial.name}: missing or empty agent/trajectory.json")
    if not trials:
        errors.append(f"{job.name}: no trials at all")
        return errors, warnings
    errors.extend(f"{task}: {len(names)} trials, batch allows exactly one"
                  for task, names in sorted(trials.items()) if len(names) > 1)
    warnings.extend(f"{task}: no trial, scores zero" for task in expected_tasks
                    if task not in trials)
    return errors, warnings


def check_zip_size(zip_path: Path) -> str | None:
    """Portal rejects packages over 200 MB."""
    size = zip_path.stat().st_size
    return None if size <= MAX_ZIP_BYTES else f"{zip_path.name}: {size} bytes over the {MAX_ZIP_BYTES} limit"


def find_secret(job: Path, secrets) -> str | None:
    """Return the first file whose bytes contain any secret marker."""
    needles = [s.encode("utf-8") for s in secrets if s]
    for path in sorted(p for p in job.rglob("*") if p.is_file()):
        data = path.read_bytes()
        for needle in needles:
            if needle in data:
                return str(path)
    return None
