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


def xml_sheets(z):
    """Read sparse OOXML cells when the task image lacks spreadsheet libraries."""
    import posixpath
    import re
    import xml.etree.ElementTree as ET

    def xml(name):
        raw = z.read(name)
        if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw or b"\0" in raw:
            raise ValueError("unsupported XML")
        return ET.fromstring(raw)

    def string(node):
        return "".join(t.text or "" for t in node.findall(".//{*}t"))

    shared = [string(x) for x in xml("xl/sharedStrings.xml").findall("{*}si")] if "xl/sharedStrings.xml" in z.namelist() else []
    links = xml("xl/_rels/workbook.xml.rels")
    targets = unique([(r.attrib["Id"], r.attrib["Target"]) for r in links
                      if r.get("TargetMode", "Internal") == "Internal"])

    def value(c):
        formula = c.find("{*}f")
        if formula is not None:
            if not formula.text:
                raise ValueError("unresolved formula")
            return "=" + formula.text
        kind = c.get("t", "n")
        raw = c.findtext("{*}v")
        if kind == "inlineStr":
            return string(c) if c.find("{*}is") is not None else None
        if raw is None:
            return None
        if kind == "s" and raw.isdecimal():
            return shared[int(raw)]
        if kind == "b" and raw in ("0", "1"):
            return raw == "1"
        if kind in ("str", "e", "d"):
            return raw
        if kind == "n":
            return int(raw) if re.fullmatch(r"-?\d+", raw) else float(raw)
        raise ValueError("invalid cell")

    remaining = 250_000
    sheets = {}
    for sheet in xml("xl/workbook.xml").findall("{*}sheets/{*}sheet"):
        name = sheet.attrib["name"]
        rid = next(v for k, v in sheet.attrib.items() if k.endswith("}id"))
        member = posixpath.normpath(posixpath.join("/xl", targets[rid])).lstrip("/")
        if name in sheets or not member.startswith("xl/worksheets/"):
            raise ValueError("invalid worksheet")
        rows = []
        for row in xml(member).findall("{*}sheetData/{*}row"):
            index = int(row.get("r", len(rows)+1))
            gap = index - 1 - len(rows)
            if gap < 0 or gap >= remaining:
                raise ValueError("invalid row")
            remaining -= gap
            rows.extend([] for _ in range(gap))
            cells = []
            for c in row.findall("{*}c"):
                ref = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]*)", c.attrib["r"])
                if not ref or int(ref[2]) != index:
                    raise ValueError("invalid cell reference")
                col = 0
                for ch in ref[1]:
                    col = 26 * col + ord(ch) - 64
                if not len(cells) < col <= min(16384, remaining):
                    raise ValueError("invalid column")
                cells.extend([None] * (col-1-len(cells)))
                cells.append(value(c))
            remaining -= max(1, len(cells))
            rows.append(cells)
        sheets[name] = rows
    if not sheets:
        raise ValueError("missing sheets")
    return sheets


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
    with ZipFile(path) as z:
        if len(z.namelist()) != len(set(z.namelist())) or sum(f.file_size for f in z.infolist()) > 32_000_000:
            raise ValueError("large workbook")
        try:
            import openpyxl
        except ModuleNotFoundError:
            data = {"sheets": xml_sheets(z)}
            openpyxl = None
    if openpyxl is not None:
        from contextlib import closing
        with closing(openpyxl.load_workbook(path, read_only=True, keep_links=False)) as book:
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
    elif ext in {".txt", ".env", ".conf", ".service", ".jobs", ".ini", ".yaml", ".yml", ".toml", ".cfg", ".md", ".xml", ".sh", ".log", ".properties"}:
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
            or p.suffix.lower() not in {".csv", ".txt", ".json", ".xlsx", ".env", ".conf", ".service", ".jobs", ".ini", ".yaml", ".yml", ".toml", ".cfg", ".md", ".xml", ".sh", ".log", ".properties"}):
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


def _canonical_sheets(payload, *, wrapped=False):
    """Excel may omit blank cells at row ends. Keep all row and column positions."""
    sheets = payload.get("sheets")
    if not isinstance(sheets, dict):
        return
    for name, rows in sheets.items():
        if wrapped and isinstance(rows, dict) and set(rows) == {"rows"}:
            rows = rows["rows"]
        if isinstance(rows, list) and all(isinstance(row, list) for row in rows):
            sheets[name] = [row[:] for row in rows]
            for row in sheets[name]:
                while row and row[-1] is None:
                    row.pop()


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
    if ui and str(values.get("state", "")).startswith("json:") and isinstance(values.get("text"), str):
        try:
            parsed_ui = json.loads(values["text"])
            if isinstance(parsed_ui, dict) and all(isinstance(k, str) for k in parsed_ui):
                values = {**values, **parsed_ui}
        except ValueError:
            pass
    if (ui and a.mode == "subset" and isinstance(values.get("state"), str)
            and isinstance(a.expected, dict) and isinstance(a.expected.get("state"), str)):
        obs_st, exp_st = values["state"], a.expected["state"]
        if "|screen:" in obs_st and "|screen:" in exp_st:
            obs_p, obs_h = obs_st.split("|screen:", 1)
            exp_p, exp_h = exp_st.split("|screen:", 1)
            if (obs_p and obs_p == exp_p
                    and len(obs_h) >= 8 and all(c in "0123456789abcdef" for c in obs_h.lower())
                    and len(exp_h) >= 8 and all(c in "0123456789abcdef" for c in exp_h.lower())):
                values = {**values, "state": exp_st, "screen_hash": obs_h}
    if not ui and a.artifact.lower().endswith(".xlsx"):
        _canonical_sheets(a.expected, wrapped=True)
        _canonical_sheets(values)
        if set(a.expected) == {"header", "rows"} and isinstance(values.get("sheets"), dict) and len(values["sheets"]) == 1:
            only_rows = next(iter(values["sheets"].values()))
            if isinstance(only_rows, list):
                values = {"header": only_rows[0] if only_rows else [], "rows": only_rows[1:]}
        elif (set(a.expected) == {"cells"} and isinstance(a.expected.get("cells"), list)
              and a.expected["cells"] and isinstance(values.get("sheets"), dict)):
            import re as _re
            obs_cells = []
            valid_cells = True
            for it in a.expected["cells"]:
                if not isinstance(it, dict) or not isinstance(it.get("sheet"), str) or not isinstance(it.get("address"), str):
                    valid_cells = False
                    break
                m_ref = _re.fullmatch(r"([A-Za-z]{1,3})([1-9][0-9]*)", it["address"].strip())
                if not m_ref:
                    valid_cells = False
                    break
                col_i = 0
                for ch in m_ref.group(1).upper():
                    col_i = 26 * col_i + (ord(ch) - 64)
                row_i = int(m_ref.group(2)) - 1
                col_i -= 1
                srows = values["sheets"].get(it["sheet"])
                actual_v = srows[row_i][col_i] if (isinstance(srows, list) and row_i < len(srows) and isinstance(srows[row_i], list) and col_i < len(srows[row_i])) else None
                obs_cells.append({"sheet": it["sheet"], "address": it["address"], "value": actual_v})
            if valid_cells:
                values = {"cells": obs_cells}
    if not ui and a.artifact.lower().endswith(".csv") and isinstance(a.expected, dict):
        if isinstance(a.expected.get("header"), list) and all(isinstance(c, (str, int, float, bool)) or c is None for c in a.expected["header"]):
            a.expected["header"] = ["" if c is None else str(c) for c in a.expected["header"]]
        if isinstance(a.expected.get("rows"), list) and all(isinstance(r, list) and all(isinstance(c, (str, int, float, bool)) or c is None for c in r) for r in a.expected["rows"]):
            a.expected["rows"] = [["" if c is None else str(c) for c in r] for r in a.expected["rows"]]
    a.observed = values
    return None
