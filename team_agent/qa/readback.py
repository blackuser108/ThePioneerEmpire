"""Fresh observations from the task container. Never ask a model to invent them."""
import json
from pathlib import PurePosixPath
import shlex


# Static code runs inside the task image, not on the Harbor host. The only
# parameters are a relative path and whether the first CSV record is a header.
_READER = r'''
import csv
import io
import json
from pathlib import Path
import sys
from zipfile import ZipFile


def unique(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("duplicate field")
    return obj


root = Path("/app/output")
path = root
for part in Path(sys.argv[1]).parts:
    path = path / part
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        raise ValueError("symlink")
if root.resolve() != root or not path.resolve().is_relative_to(root):
    raise ValueError("outside output")
if not path.is_file() or path.stat().st_size > 8_000_000:
    raise ValueError("unsupported output")

ext = path.suffix.lower()
if ext == ".xlsx":
    import openpyxl
    with ZipFile(path) as z:
        if sum(f.file_size for f in z.infolist()) > 32_000_000:
            raise ValueError("large workbook")
    book = openpyxl.load_workbook(path, read_only=True, keep_links=False)
    try:
        sheets = {}
        remaining = 250_000
        for sheet in book.worksheets:
            # Ignore declared dimensions so a truncated range cannot hide rows.
            sheet.reset_dimensions()
            rows = []
            for row in sheet.iter_rows(values_only=True):
                remaining -= max(1, len(row))
                if remaining < 0:
                    raise ValueError("large sheet")
                rows.append(list(row))
            sheets[sheet.title] = rows
        data = {"sheets": sheets}
    finally:
        book.close()
else:
    text = path.read_bytes().decode("utf-8-sig")
    if ext == ".json":
        data = json.loads(text, object_pairs_hook=unique)
        if not isinstance(data, dict):
            data = {"value": data}
    elif ext == ".csv":
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        data = {"header": next(reader)} if sys.argv[2] == "1" else {}
        data["rows"] = list(reader)
    elif ext == ".txt":
        data = {"text": text}
    else:
        raise ValueError("unsupported output")
payload = json.dumps(data, allow_nan=False, default=str, separators=(",", ":"))
if len(payload) > 16_000_000:
    raise ValueError("large observation")
print(payload)
'''


def file_command(artifact, header):
    p = PurePosixPath(artifact)
    if p.is_absolute():
        p = p.relative_to("/app/output")
    if (".." in p.parts or "\\" in artifact or "\x00" in artifact
            or p.suffix.lower() not in {".csv", ".txt", ".json", ".xlsx"}):
        raise ValueError("invalid output path")
    return shlex.join(["python3", "-I", "-c", _READER, str(p), "1" if header else "0"])


async def _verify_copy(a, ctx, source, timeout_ms):
    from ..contracts import Request, check
    from ..data import handle
    if source not in a.evidence or set(a.expected) != {"sha256"} or a.mode != "exact":
        return "copy requires source evidence and an exact digest"
    for path in (source, a.artifact):
        req = Request(version="2.1", call_id="copy-readback", timeout_ms=timeout_ms,
                      args={"tool": "data.run", "engine": "linux", "task": "verify copy",
                            "inputs": [path], "params": {"operation": "sha256"}})
        result = check(req, await handle(req, ctx))
        if not result.success:
            return "copy unavailable"
        digest = result.data["result"]["sha256"]
        if path == source and digest != a.expected["sha256"]:
            return "source digest mismatch"
        a.observed = {"sha256": digest}
    return None


async def re_read(a, ctx, timeout_ms):
    """Only an explicit None context is allowed to use test fixture data."""
    if ctx is None:
        return None
    a.observed = {}
    try:
        source = getattr(ctx, "copies", {}).get(a.artifact)
        if source:
            return await _verify_copy(a, ctx, source, timeout_ms)
        ui = a.artifact.startswith("ui:")
        if ui:
            target = a.artifact[3:].strip()
            if not target:
                return "missing UI target"
            reply = await ctx.readback(target, timeout_ms)
        else:
            command = file_command(a.artifact, "header" in a.expected)
            code, reply, _ = await ctx.exec(command, timeout_ms)
            if code != 0:
                return "readback failed"
    except Exception:
        # Do not copy paths, file data or gateway diagnostics to the model.
        return "readback failed"
    try:
        values = reply if ui else json.loads(reply)
        if not isinstance(values, dict) or not all(isinstance(k, str) for k in values):
            return "unreadable readback"
        json.dumps(values, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return "unreadable readback"
    a.observed = values
    return None
