"""Offline rehearsal of the pre-pack checklist (plan E5, section 7.1).

Mirrors the kit's own pack checks on a synthetic job tree so the checklist is
readable and testable without jobs, the kit or the grader. Feed it a fixture
directory shaped like a Harbor job: config.json, result.json (job), one
directory per trial with config.json, result.json, agent/trajectory.json.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import stat
import zipfile
import zlib

MAX_ZIP_BYTES = 200 * 10**6  # portal limit, same as the kit's MAX_ZIP_BYTES


def _unique(pairs):
    data = dict(pairs)
    if len(pairs) != len(data):
        raise ValueError("duplicate JSON key")
    return data


def _read_json(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    except (OSError, ValueError, KeyError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _trial_task(trial: Path) -> str | None:
    res = _read_json(trial / "result.json")
    task = res.get("task_name") if res else None
    return task.split("/")[-1] if isinstance(task, str) and task else None


def _has_model_trace(trace):
    events = trace.get("events") if trace else None
    if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
        return False
    models = [e for e in events if e.get("type") == "model"]
    for event in models:
        try:
            response = event["response"]
            if not event["response_id"] or response["id"] != event["response_id"]:
                return False
            message = response["choices"][0]["message"]
            if not isinstance(message, dict) or not (message.get("content") or message.get("tool_calls")):
                return False
        except (KeyError, IndexError, TypeError):
            return False
    return bool(models)


def check_job(job: Path, expected_tasks, checksums=None, harness_sha=None, *, strict=False):
    """Return (errors, warnings). Errors block pack; warnings mean zero-score trials."""
    errors, warnings = [], []
    if _read_json(job / "config.json") is None:
        return [f"{job.name}: missing job config.json"], warnings
    job_id = (_read_json(job / "result.json") or {}).get("id")
    if not job_id:
        errors.append(f"{job.name}: missing or broken job result.json")
    if harness_sha:
        recorded = (_read_json(job / "result.json") or {}).get("harness_version")
        if recorded != harness_sha:
            errors.append(f"{job.name}: harness_version {recorded!r} != recorded SHA {harness_sha!r}")
    trials = {}
    changed = completed = 0
    for trial in sorted((p for p in job.iterdir() if p.is_dir()), key=lambda p: p.name):
        task = _trial_task(trial)
        if task is None:
            trials.setdefault(trial.name.rpartition("__")[0] or trial.name,
                              []).append(trial.name)
            warnings.append(f"{trial.name}: missing or broken result.json")
            continue
        trials.setdefault(task, []).append(trial.name)
        res = _read_json(trial / "result.json") or {}
        completed += 1
        if res.get("exception_info") is not None:
            warnings.append(f"{trial.name}: trial exception")
        if checksums is not None and checksums.get(task) != res.get("task_checksum"):
            changed += 1
            warnings.append(f"{trial.name}: task_checksum differs from released kit")
        if job_id and (_read_json(trial / "config.json") or {}).get("job_id") != job_id:
            warnings.append(f"{trial.name}: job_id differs from the job (foreign trial)")
        trajectory = trial / "agent" / "trajectory.json"
        trace = _read_json(trajectory)
        if not trace or (strict and not _has_model_trace(trace)):
            warnings.append(f"{trial.name}: missing or broken agent/trajectory.json")
    if not trials:
        errors.append(f"{job.name}: no trials at all")
        return errors, warnings
    if changed and changed == completed:
        errors.append("all trial checksums differ from the released kit")
    errors.extend(f"{task}: unexpected task" for task in sorted(set(trials) - set(expected_tasks)))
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


def _verify_files(archive, secrets):
    """Bound resource use and verify CRCs, paths, sizes and member digests."""
    infos = archive.infolist()
    if len(infos) > 100_000 or sum(f.file_size for f in infos) > 2_000_000_000:
        raise ValueError("archive too large for local audit")
    names = set()
    digests = {}
    needles = [s.encode() for s in secrets if s]
    overlap = max((len(n) - 1 for n in needles), default=0)
    for info in infos:
        name = info.filename
        parts = name.removesuffix("/").split("/")
        if (name in names or name != info.orig_filename or "\\" in name
                or any(p in {"", ".", ".."} for p in parts)
                or not (name.startswith("job/") or name == "manifest.json")
                or info.flag_bits & 1 or stat.S_ISLNK(info.external_attr >> 16)):
            raise ValueError("invalid or duplicate member")
        names.add(name)
        if info.is_dir() and info.file_size:
            raise ValueError("nonempty directory")
        if name.endswith(".json") and info.file_size > 64_000_000:
            raise ValueError("JSON too large for local audit")
        digest = hashlib.sha256()
        tail = b""
        with archive.open(info) as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
                if needles:
                    window = tail + chunk
                    if any(marker in window for marker in needles):
                        raise ValueError("secret marker")
                    tail = window[-overlap:] if overlap else b""
        if not info.is_dir() and name != "manifest.json":
            digests[name] = digest.hexdigest()
    return digests


def check_zip(zip_path: Path, checksums: dict[str, str], *, batch_id: str,
              release: str, harness_sha: str, harbor_version: str,
              track2_version: str, secrets=()):
    """Audit a packed batch against the run ledger and released checksums.

    Requires all 100 task IDs. Both errors and warnings require review.
    No extraction, modification, inference or submission takes place.
    """
    expected = dict(batch_id=batch_id, release=release, harness_version=harness_sha,
                    harbor_version=harbor_version, track2_version=track2_version)
    if len(checksums) != 100 or not all(checksums.values()) or not all(expected.values()):
        return ["need complete run metadata and checksums for 100 tasks"], []
    try:
        issue = check_zip_size(zip_path)
        if issue:
            return [issue], []
        with zipfile.ZipFile(zip_path, "r") as archive:
            digests = _verify_files(archive, secrets)
            root = zipfile.Path(archive)
            manifest = _read_json(root / "manifest.json")
            if (not manifest or type(manifest.get("manifest_version")) is not int
                    or manifest["manifest_version"] != 1):
                return ["missing, broken or unsupported manifest.json"], []
            errors = [f"manifest {k} differs from run ledger"
                      for k, v in expected.items() if manifest.get(k) != v]
            if not digests or manifest.get("files") != digests:
                errors.append("manifest file set or SHA-256 mismatch")
            if errors:
                return errors, []
            errors, warnings = check_job(root / "job", checksums, checksums, strict=True)
            if warnings:
                errors.append("batch has incomplete or inconsistent trial evidence")
            return errors, warnings
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, EOFError,
            zipfile.BadZipFile, zlib.error):
        return ["unsafe or unreadable archive, duplicate entry or secret marker"], []
