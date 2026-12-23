"""Bounded file and tabular operations for the v2.1 data tools."""
import base64
import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shlex
import sqlite3
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import zlib

from ..contracts import Context, Failure, Request, Result

_CONTRACT_IMPORT = "from ..contracts import Context, Failure, Request, Result"
_WORKER_CONTRACTS = """
from types import SimpleNamespace as _SimpleNamespace
Context = Request = object
Failure = Result = lambda **values: _SimpleNamespace(**values)
"""
_FS_ROOT = Path("/")
_MAX_FILE = 20 * 1024 * 1024
_MAX_ZIP = 40 * 1024 * 1024
_MAX_ROWS = 100_000
_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CELL = re.compile(r"^([A-Z]{1,3})([1-9][0-9]*)$")


class DataError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def _path(raw, output=False, exists=True):
    if not isinstance(raw, str) or not raw.startswith("/app/"):
        raise DataError("INVALID_INPUT", "path must be inside /app")
    parts = PurePosixPath(raw).parts
    if ".." in parts or "\\" in raw:
        raise DataError("INVALID_INPUT", "path traversal is not allowed")
    root_parts = ("app", "output") if output else ("app",)
    if parts[:len(root_parts) + 1] != ("/",) + root_parts:
        raise DataError("INVALID_INPUT", "path is outside the permitted directory")
    root = _FS_ROOT.joinpath(*root_parts)
    target = _FS_ROOT.joinpath(*parts[1:])
    try:
        app_root = _FS_ROOT / "app"
        app = app_root.resolve(strict=True)
        base = root.resolve(strict=True)
        if output:
            base.relative_to(app)
        parent = target.parent.resolve(strict=True)
        parent.relative_to(base)
        if target.is_symlink():
            raise DataError("INVALID_INPUT", "symbolic-link paths are not allowed")
        if exists:
            resolved = target.resolve(strict=True)
            resolved.relative_to(base)
            if not resolved.is_file():
                raise DataError("INVALID_INPUT", "path must be a regular file")
            target = resolved
        else:
            target = parent / target.name
    except ValueError as exc:
        raise DataError("INVALID_INPUT", "path escapes the permitted directory") from exc
    except FileNotFoundError as exc:
        raise DataError("INVALID_INPUT", "file or parent directory does not exist") from exc
    return target


def _read_bytes(path):
    if path.stat().st_size > _MAX_FILE:
        raise DataError("INVALID_INPUT", "file exceeds the size limit")
    return path.read_bytes()


def _csv(path):
    try:
        text = _read_bytes(path).decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(text, newline="")))
    except (UnicodeError, csv.Error) as exc:
        raise DataError("INVALID_INPUT", "invalid UTF-8 CSV") from exc
    if len(rows) > _MAX_ROWS:
        raise DataError("INVALID_INPUT", "CSV exceeds the row limit")
    if rows and any(len(row) != len(rows[0]) for row in rows[1:]):
        raise DataError("INVALID_INPUT", "CSV rows have inconsistent column counts")
    return (rows[0], rows[1:]) if rows else ([], [])


def _zip_entries(path):
    try:
        archive = zipfile.ZipFile(path)
        infos = archive.infolist()
        total = 0
        names = set()
        for info in infos:
            name = PurePosixPath(info.filename)
            if (name.is_absolute() or ".." in name.parts or "\\" in info.filename
                    or info.filename in names or info.flag_bits & 1):
                raise DataError("INVALID_INPUT", "unsafe or duplicate ZIP member")
            names.add(info.filename)
            total += info.file_size
            if info.file_size > _MAX_FILE or total > _MAX_ZIP:
                raise DataError("INVALID_INPUT", "workbook exceeds the unpacked size limit")
        return archive, names
    except zipfile.BadZipFile as exc:
        raise DataError("INVALID_INPUT", "invalid XLSX archive") from exc
    except DataError:
        if "archive" in locals():
            archive.close()
        raise


def _xlsx(path):
    archive, names = _zip_entries(path)
    try:
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
        rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        relations = {item.attrib["Id"]: item.attrib["Target"] for item in rels.findall(f"{{{_PKG_NS}}}Relationship")}
        shared = []
        if "xl/sharedStrings.xml" in names:
            shared_root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            shared = ["".join(t.text or "" for t in item.iter(f"{{{_MAIN_NS}}}t"))
                      for item in shared_root.findall(f"{{{_MAIN_NS}}}si")]
        sheets = {}
        for sheet in workbook.findall(f".//{{{_MAIN_NS}}}sheet"):
            name = sheet.attrib["name"]
            target = relations.get(sheet.attrib.get(f"{{{_REL_NS}}}id"))
            if not target:
                raise DataError("INVALID_INPUT", "workbook sheet relationship is missing")
            member = posixpath.normpath(
                target.lstrip("/") if target.startswith("/") else posixpath.join("xl", target))
            if member.startswith("../") or member not in names:
                raise DataError("INVALID_INPUT", "workbook sheet path is invalid")
            root = ET.fromstring(archive.read(member))
            rows = []
            for row in root.findall(f".//{{{_MAIN_NS}}}sheetData/{{{_MAIN_NS}}}row"):
                cells = {}
                for cell in row.findall(f"{{{_MAIN_NS}}}c"):
                    match = _CELL.fullmatch(cell.attrib.get("r", ""))
                    if not match:
                        raise DataError("INVALID_INPUT", "workbook contains an invalid cell reference")
                    col = _column_number(match.group(1))
                    kind = cell.attrib.get("t")
                    value = cell.find(f"{{{_MAIN_NS}}}v")
                    if kind == "inlineStr":
                        parsed = "".join(t.text or "" for t in cell.iter(f"{{{_MAIN_NS}}}t"))
                    elif value is None:
                        parsed = None
                    elif kind == "s":
                        try:
                            parsed = shared[int(value.text)]
                        except (ValueError, IndexError, TypeError) as exc:
                            raise DataError("INVALID_INPUT", "invalid shared-string reference") from exc
                    elif kind == "b":
                        parsed = value.text == "1"
                    elif kind == "e":
                        parsed = value.text
                    else:
                        parsed = _number(value.text)
                    cells[col] = parsed
                if cells:
                    rows.append([cells.get(i) for i in range(1, max(cells) + 1)])
                    if len(rows) > _MAX_ROWS:
                        raise DataError("INVALID_INPUT", "worksheet exceeds the row limit")
            sheets[name] = (member, root, rows)
        return archive, names, sheets
    except (KeyError, ET.ParseError, RuntimeError) as exc:
        raise DataError("INVALID_INPUT", "invalid XLSX workbook structure") from exc
    except Exception:
        archive.close()
        raise


def _number(raw):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return raw
    if not math.isfinite(value):
        raise DataError("INVALID_INPUT", "workbook contains a non-finite number")
    return int(value) if value.is_integer() else value


def _column_number(value):
    number = 0
    for char in value:
        number = number * 26 + ord(char) - 64
    return number


def _serialize_xml(root, original):
    declarations = re.findall(rb'xmlns(?::([\w.-]+))?=["\']([^"\']+)["\']', original)
    for prefix, uri in declarations:
        name = prefix.decode("ascii") if prefix else ""
        if not name.startswith("ns") or not name[2:].isdigit():
            ET.register_namespace(name, uri.decode("utf-8"))
    encoded = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    start = encoded.index(b">")
    root_end = encoded.index(b">", start + 1)
    opening = encoded[start + 1:root_end]
    additions = []
    for prefix, uri in declarations:
        attribute = b"xmlns:" + prefix + b"=" if prefix else b"xmlns="
        if attribute not in opening:
            additions.append(b" " + attribute + b'"' + uri + b'"')
    if additions:
        encoded = encoded[:root_end] + b"".join(additions) + encoded[root_end:]
    return encoded


def _inspect(path):
    suffix = path.suffix.lower()
    if suffix == ".csv":
        header, rows = _csv(path)
        return f"CSV columns={len(header)} rows={len(rows)} header={header}", rows[:5]
    if suffix == ".json":
        try:
            value = json.loads(_read_bytes(path))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise DataError("INVALID_INPUT", "invalid UTF-8 JSON") from exc
        sample = value[:5] if isinstance(value, list) else [value]
        return f"JSON type={type(value).__name__}", sample
    if suffix == ".xlsx":
        archive, _, sheets = _xlsx(path)
        try:
            name = next(iter(sheets), None)
            rows = sheets[name][2] if name is not None else []
            summary = "; ".join(f"{sheet}: {len(data[2])} rows" for sheet, data in sheets.items())
            return f"XLSX sheets={summary}", rows[:5]
        finally:
            archive.close()
    raise DataError("INVALID_INPUT", "supported files are CSV, JSON and XLSX")


def _csv_payload(content):
    if not isinstance(content, dict) or set(content) != {"header", "rows"}:
        raise DataError("INVALID_INPUT", "CSV content requires header and rows")
    header, rows = content["header"], content["rows"]
    if (not isinstance(header, list) or not header or not all(isinstance(v, str) for v in header)
            or not isinstance(rows, list) or len(rows) > _MAX_ROWS):
        raise DataError("INVALID_INPUT", "invalid CSV header or rows")
    if any(not isinstance(row, list) or len(row) != len(header)
           or any(not _csv_value(value) for value in row) for row in rows):
        raise DataError("INVALID_INPUT", "CSV rows must match the header and contain scalar values")
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return output.getvalue()


def _csv_value(value):
    return value is None or type(value) in (str, int, float, bool) and (
        not isinstance(value, float) or math.isfinite(value))


def _write_atomic(path, content):
    if len(content) > _MAX_FILE:
        raise DataError("INVALID_INPUT", "output exceeds the size limit")
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None and tmp.exists():
            tmp.unlink()


def _cell_value(cell, value):
    for child in list(cell):
        cell.remove(child)
    if value is None:
        cell.attrib.pop("t", None)
    elif isinstance(value, str):
        cell.set("t", "inlineStr")
        node = ET.SubElement(cell, f"{{{_MAIN_NS}}}is")
        text = ET.SubElement(node, f"{{{_MAIN_NS}}}t")
        if value != value.strip():
            text.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        text.text = value
    elif type(value) is bool:
        cell.set("t", "b")
        ET.SubElement(cell, f"{{{_MAIN_NS}}}v").text = "1" if value else "0"
    elif type(value) in (int, float) and (not isinstance(value, float) or math.isfinite(value)):
        cell.attrib.pop("t", None)
        ET.SubElement(cell, f"{{{_MAIN_NS}}}v").text = str(value)
    else:
        raise DataError("INVALID_INPUT", "workbook cell values must be finite JSON scalars")


def _edit_xlsx(source, target, content):
    archive, names, sheets = _xlsx(source)
    try:
        if not isinstance(content, dict) or set(content) != {"cells"} or not isinstance(content["cells"], list):
            raise DataError("INVALID_INPUT", "XLSX content requires a cells list")
        updates = {}
        for item in content["cells"]:
            if not isinstance(item, dict) or set(item) != {"sheet", "address", "value"}:
                raise DataError("INVALID_INPUT", "each XLSX cell requires sheet, address and value")
            sheet, address, value = item["sheet"], item["address"], item["value"]
            if sheet not in sheets or not isinstance(address, str) or not _CELL.fullmatch(address):
                raise DataError("INVALID_INPUT", "unknown sheet or invalid cell address")
            if not _csv_value(value):
                raise DataError("INVALID_INPUT", "workbook cell values must be finite JSON scalars")
            key = (sheet, address)
            if key in updates:
                raise DataError("INVALID_INPUT", "duplicate XLSX cell update")
            updates[key] = value
        changed = {}
        for (sheet_name, address), value in updates.items():
            member, root, _ = sheets[sheet_name]
            sheet_data = root.find(f"{{{_MAIN_NS}}}sheetData")
            if sheet_data is None:
                sheet_data = ET.SubElement(root, f"{{{_MAIN_NS}}}sheetData")
            match = _CELL.fullmatch(address)
            row_number = int(match.group(2))
            row = next((item for item in sheet_data.findall(f"{{{_MAIN_NS}}}row")
                        if int(item.attrib.get("r", "0")) == row_number), None)
            if row is None:
                row = ET.Element(f"{{{_MAIN_NS}}}row", {"r": str(row_number)})
                row_index = next((i for i, item in enumerate(sheet_data)
                                  if int(item.attrib.get("r", "0")) > row_number), len(sheet_data))
                sheet_data.insert(row_index, row)
            cell = next((item for item in row.findall(f"{{{_MAIN_NS}}}c")
                         if item.attrib.get("r") == address), None)
            if cell is None:
                cell = ET.Element(f"{{{_MAIN_NS}}}c", {"r": address})
                col = _column_number(match.group(1))
                cell_index = next((i for i, item in enumerate(row)
                                   if item.tag.endswith("}c") and _CELL.fullmatch(item.attrib.get("r", ""))
                                   and _column_number(_CELL.fullmatch(item.attrib["r"]).group(1)) > col),
                                  len(row))
                row.insert(cell_index, cell)
            _cell_value(cell, value)
            changed[member] = root
        entries = {name: archive.read(name) for name in names}
        for member, root in changed.items():
            entries[member] = _serialize_xml(root, entries[member])
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as result:
            for name, data in entries.items():
                result.writestr(name, data)
        _write_atomic(target, output.getvalue())
        return {f"{sheet}!{address}": value for (sheet, address), value in updates.items()}
    finally:
        archive.close()


def _run_csv(operation, inputs, params):
    if not inputs:
        raise DataError("INVALID_INPUT", "this operation requires one CSV input")
    path = _path(inputs[0])
    if path.suffix.lower() != ".csv":
        raise DataError("INVALID_INPUT", "operation requires a CSV input")
    header, rows = _csv(path)
    if operation == "read":
        return {"header": header, "rows": rows}
    column = params.get("column")
    if column not in header:
        raise DataError("INVALID_INPUT", "column is not present in the CSV header")
    index = header.index(column)
    if operation == "filter":
        if "equals" not in params:
            raise DataError("INVALID_INPUT", "filter requires equals")
        return {"header": header, "rows": [row for row in rows if row[index] == str(params["equals"])]}
    if operation == "sort":
        if "descending" in params and type(params["descending"]) is not bool:
            raise DataError("INVALID_INPUT", "descending must be boolean")
        return {"header": header, "rows": sorted(rows, key=lambda row: row[index],
                reverse=params.get("descending", False))}
    if operation == "sum_column":
        try:
            values = [float(row[index]) for row in rows]
        except ValueError as exc:
            raise DataError("INVALID_INPUT", "sum column contains a non-number") from exc
        if any(not math.isfinite(value) for value in values):
            raise DataError("INVALID_INPUT", "sum column contains a non-finite number")
        total = sum(values)
        return {"sum": int(total) if total.is_integer() else total}
    raise DataError("INVALID_INPUT", "unsupported CSV operation")


def _run_sql(inputs, params):
    if not inputs or not isinstance(params.get("query"), str):
        raise DataError("INVALID_INPUT", "SQL requires a CSV input and a SELECT query")
    header, rows = _csv(_path(inputs[0]))
    if not header or len(set(header)) != len(header) or any(not name for name in header):
        raise DataError("INVALID_INPUT", "SQL input requires unique, non-empty CSV headers")
    db = sqlite3.connect(":memory:")
    try:
        columns = ", ".join('"' + value.replace('"', '""') + '" TEXT' for value in header)
        db.execute(f"CREATE TABLE data ({columns})")
        quoted = ", ".join('"' + value.replace('"', '""') + '"' for value in header)
        marks = ",".join("?" for _ in header)
        db.executemany(f"INSERT INTO data ({quoted}) VALUES ({marks})", rows)

        def authorize(action, arg1, arg2, database, trigger):
            if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_READ and database == "main" and arg1 == "data":
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION and (arg2 or arg1).lower() in {
                    "abs", "avg", "coalesce", "count", "ifnull", "length", "lower",
                    "max", "min", "round", "sum", "trim", "upper"}:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        db.set_authorizer(authorize)
        db.set_progress_handler(lambda: 1, 100_000)
        cursor = db.execute(params["query"])
        if cursor.description is None:
            raise DataError("INVALID_INPUT", "SQL must return rows")
        result = cursor.fetchmany(10_001)
        if len(result) > 10_000:
            raise DataError("INVALID_INPUT", "SQL result exceeds the row limit")
        return {"columns": [column[0] for column in cursor.description],
                "rows": [list(row) for row in result]}
    except sqlite3.Error as exc:
        raise DataError("INVALID_INPUT", "SQL failed or attempted a forbidden operation") from exc
    finally:
        db.close()


def _run_linux(operation, inputs, params):
    if len(inputs) != 1:
        raise DataError("INVALID_INPUT", "Linux operations require exactly one /app path")
    path = _path(inputs[0], exists=operation != "list")
    if operation == "list":
        if not path.is_dir():
            raise DataError("INVALID_INPUT", "list requires a directory")
        return {"entries": [{"name": item.name, "directory": item.is_dir() and not item.is_symlink()}
                            for item in sorted(path.iterdir(), key=lambda item: item.name)
                            if not item.is_symlink()][:1000]}
    if operation == "stat":
        info = path.stat()
        return {"name": path.name, "size": info.st_size, "directory": path.is_dir()}
    data = _read_bytes(path)
    if operation == "sha256":
        return {"sha256": hashlib.sha256(data).hexdigest()}
    if operation == "wc":
        return {"bytes": len(data), "lines": data.count(b"\n")}
    if operation == "grep":
        needle = params.get("text")
        if not isinstance(needle, str) or not needle:
            raise DataError("INVALID_INPUT", "grep requires a non-empty literal text")
        try:
            lines = data.decode("utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise DataError("INVALID_INPUT", "grep input must be UTF-8 text") from exc
        return {"matches": [{"line": i, "text": line[:1000]} for i, line in enumerate(lines, 1)
                            if needle in line][:1000]}
    raise DataError("INVALID_INPUT", "Linux operation is not in the read-only allowlist")


def _run(args):
    params = args.params
    if args.engine == "python":
        operation = params.get("operation", "sum" if "items" in params else "")
        if operation == "sum":
            items = params.get("items")
            if not isinstance(items, list) or any(type(value) not in (int, float) for value in items):
                raise DataError("INVALID_INPUT", "sum requires a numeric items list")
            if any(isinstance(value, float) and not math.isfinite(value) for value in items):
                raise DataError("INVALID_INPUT", "sum requires finite numbers")
            total = sum(items)
            if isinstance(total, float) and not math.isfinite(total):
                raise DataError("INVALID_INPUT", "sum result is not finite")
            return {"sum": total}
        return _run_csv(operation, args.inputs, params)
    if args.engine == "excel":
        if params.get("operation", "read") != "read" or len(args.inputs) != 1:
            raise DataError("INVALID_INPUT", "Excel run supports read of one workbook")
        path = _path(args.inputs[0])
        archive, _, sheets = _xlsx(path)
        try:
            return {"sheets": {name: {"rows": data[2][:_MAX_ROWS]} for name, data in sheets.items()}}
        finally:
            archive.close()
    if args.engine == "sql":
        return _run_sql(args.inputs, params)
    if args.engine == "linux":
        return _run_linux(params.get("operation", ""), args.inputs, params)
    raise DataError("INVALID_INPUT", "unsupported engine")


async def _handle_local(req: Request, ctx: Context) -> Result:
    args = req.args
    mutated = False
    try:
        if args.tool == "data.inspect":
            path = _path(args.path)
            summary, sample = _inspect(path)
            data = {"summary": summary, "sample": sample[:5]}
            evidence = [f"Inspected {path.name}; sample rows={len(data['sample'])}"]
        elif args.tool == "data.write":
            target = _path(args.path, output=True, exists=False)
            if args.path.lower().endswith(".csv"):
                payload = _csv_payload(args.content).encode("utf-8")
                _write_atomic(target, payload)
                mutated = True
                header, rows = _csv(target)
                expected = list(csv.reader(io.StringIO(payload.decode("utf-8"), newline="")))
                if [header] + rows != expected:
                    raise DataError("VERIFY_FAILED", "CSV readback did not match written rows")
            elif args.path.lower().endswith(".json"):
                if args.source is not None:
                    raise DataError("INVALID_INPUT", "JSON write does not accept source")
                try:
                    payload = json.dumps(args.content, ensure_ascii=False, allow_nan=False).encode("utf-8")
                except (TypeError, ValueError) as exc:
                    raise DataError("INVALID_INPUT", "content is not valid JSON") from exc
                _write_atomic(target, payload)
                mutated = True
                if json.loads(_read_bytes(target)) != args.content:
                    raise DataError("VERIFY_FAILED", "JSON readback did not match written content")
            elif args.path.lower().endswith(".xlsx"):
                if args.source is None:
                    raise DataError("INVALID_INPUT", "XLSX write requires a source workbook")
                source = _path(args.source)
                if source == target:
                    raise DataError("INVALID_INPUT", "XLSX source and output must differ")
                expected = _edit_xlsx(source, target, args.content)
                mutated = True
                archive, _, sheets = _xlsx(target)
                try:
                    observed = {}
                    for key in expected:
                        sheet, address = key.split("!", 1)
                        member, root, _ = sheets[sheet]
                        row_number = int(_CELL.fullmatch(address).group(2))
                        row = next((r for r in root.findall(f".//{{{_MAIN_NS}}}row")
                                    if int(r.attrib.get("r", "0")) == row_number), None)
                        cell = next((c for c in row.findall(f"{{{_MAIN_NS}}}c")
                                     if c.attrib.get("r") == address), None) if row is not None else None
                        observed[key] = _cell_readback(cell, archive)
                    if observed != expected:
                        raise DataError("VERIFY_FAILED", "XLSX readback did not match requested cells")
                finally:
                    archive.close()
            else:
                raise DataError("INVALID_INPUT", "supported output files are CSV, JSON and XLSX")
            data = {"path": args.path, "verified": True}
            evidence = [f"Read back {Path(args.path).name}; output verified"]
        elif args.tool == "data.run":
            data = {"result": _run(args)}
            evidence = [f"Completed bounded {args.engine} operation"]
        else:
            raise DataError("INVALID_INPUT", "unsupported data tool")
        return Result(version=req.version, call_id=req.call_id, success=True,
                      data=data, evidence=evidence, error=None)
    except DataError as exc:
        if mutated:
            exc = DataError("UNKNOWN_EFFECT", f"output may have changed; read it again: {exc}")
        return Result(version=req.version, call_id=req.call_id, success=False,
                      data={}, evidence=[], error=Failure(code=exc.code, message=str(exc), retryable=False))
    except (OSError, UnicodeError, csv.Error, zipfile.BadZipFile, ET.ParseError,
            sqlite3.Error, ValueError, TypeError) as exc:
        if mutated:
            return Result(version=req.version, call_id=req.call_id, success=False,
                          data={}, evidence=[], error=Failure(code="UNKNOWN_EFFECT",
                              message=f"output may have changed; read it again: {type(exc).__name__}: {exc}",
                              retryable=False))
        return Result(version=req.version, call_id=req.call_id, success=False,
                      data={}, evidence=[], error=Failure(code="INTERNAL",
                          message=f"{type(exc).__name__}: {exc}", retryable=False))


def _cell_readback(cell, archive):
    if cell is None:
        return None
    kind = cell.attrib.get("t")
    if kind == "inlineStr":
        return "".join(t.text or "" for t in cell.iter(f"{{{_MAIN_NS}}}t"))
    value = cell.find(f"{{{_MAIN_NS}}}v")
    if value is None:
        return None
    if kind == "b":
        return value.text == "1"
    return _number(value.text)


def _worker_command(req):
    source = Path(__file__).read_text(encoding="utf-8")
    if _CONTRACT_IMPORT not in source:
        raise RuntimeError("data worker contract import changed")
    source = source.replace(_CONTRACT_IMPORT, _WORKER_CONTRACTS, 1)
    entry = """
import asyncio as _asyncio
import json as _json
import sys as _sys
from types import SimpleNamespace as _SimpleNamespace

_payload = _json.loads(_sys.argv[1])
_request = _SimpleNamespace(
    version=_payload["version"],
    call_id=_payload["call_id"],
    args=_SimpleNamespace(**_payload["args"]),
)
_result = _asyncio.run(_handle_local(_request, None))
print(_json.dumps({
    "version": _result.version,
    "call_id": _result.call_id,
    "success": _result.success,
    "data": _result.data,
    "evidence": _result.evidence,
    "error": vars(_result.error) if _result.error is not None else None,
}, ensure_ascii=False, allow_nan=False))
"""
    payload = json.dumps({
        "version": req.version,
        "call_id": req.call_id,
        "args": req.args.model_dump(mode="json"),
    }, ensure_ascii=False, allow_nan=False)
    packed_source = base64.b85encode(zlib.compress((source + entry).encode("utf-8"), 9)).decode("ascii")
    bootstrap = "import base64,zlib; exec(zlib.decompress(base64.b85decode({})))".format(
        repr(packed_source))
    return "python3 -c {} {}".format(shlex.quote(bootstrap), shlex.quote(payload))


def _transport_failure(req, code, message):
    return Result(
        version=req.version,
        call_id=req.call_id,
        success=False,
        data={},
        evidence=[],
        error=Failure(code=code, message=message, retryable=False),
    )


def _reject_json_constant(value):
    raise ValueError(f"invalid JSON number: {value}")


async def handle(req: Request, ctx: Context) -> Result:
    execute = getattr(ctx, "exec", None)
    if execute is None:
        return _transport_failure(req, "UNAVAILABLE", "task container execution is unavailable")

    write = req.args.tool == "data.write"
    try:
        exit_code, stdout, stderr = await execute(_worker_command(req), req.timeout_ms)
        if type(exit_code) is not int or not isinstance(stdout, str) or not isinstance(stderr, str):
            raise ValueError("task container returned an invalid execution result")
        if exit_code != 0:
            if write:
                return _transport_failure(req, "UNKNOWN_EFFECT",
                                          "task container failed after dispatch; read output before retrying")
            return _transport_failure(req, "INTERNAL", "task container data operation failed")
        response = json.loads(stdout, parse_constant=_reject_json_constant)
        result = Result.model_validate(response)
        if result.call_id != req.call_id or result.version != req.version:
            raise ValueError("task container returned a mismatched response")
        return result
    except TimeoutError:
        if write:
            return _transport_failure(req, "UNKNOWN_EFFECT",
                                      "task container timed out after dispatch; read output before retrying")
        return _transport_failure(req, "TIMEOUT", "task container data operation timed out")
    except OSError as exc:
        if write:
            return _transport_failure(req, "UNKNOWN_EFFECT",
                                      f"task container failed after dispatch; read output before retrying: {exc}")
        return _transport_failure(req, "UNAVAILABLE", f"task container execution failed: {exc}")
    except (ValueError, TypeError) as exc:
        if write:
            return _transport_failure(req, "UNKNOWN_EFFECT",
                                      f"write result is unknown; read output before retrying: {exc}")
        return _transport_failure(req, "INTERNAL", f"invalid task container response: {exc}")
