"""Atomic per-task trajectory records."""
import json
import os
from pathlib import Path
import re
import tempfile


_SECRET = re.compile(
    r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+|"
    r"((?:api[_-]?key|authorization|token|password|cookie|session|llmVirtualKey)\s*[:=]\s*)[^\s,;]+"
)


def _clean(value):
    if isinstance(value, str):
        return _SECRET.sub(lambda match: (match.group(1) or match.group(2)) + "[REDACTED]", value)
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if re.search(r"(?i)(api[_-]?key|authorization|password|secret|cookie|session|llmVirtualKey|^token$|gui_token)", key)
            else _clean(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    return value


class Trajectory:
    def __init__(self, logs_dir):
        self.path = Path(logs_dir) / "trajectory.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            raise FileExistsError(f"refusing to overwrite existing trajectory: {self.path}")
        self.events = []
        self._write()

    def append(self, event):
        self.events.append(_clean({"sequence": len(self.events) + 1, **event}))
        self._write()

    def _write(self):
        payload = json.dumps(
            {"version": "2.1", "events": self.events},
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
