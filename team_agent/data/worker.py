"""Python source shipped to the task. No runtime host file access."""

WORKER = r'''
import _strptime
import ast
import csv
from datetime import datetime as _dt_warm
_dt_warm.strptime('2020-01-01', '%Y-%m-%d')
import gzip
import hashlib
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import sqlite3
import sys
import tarfile
from html.parser import HTMLParser
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import warnings
import xml.etree.ElementTree as ET
import zipfile
warnings.filterwarnings("ignore")
from types import SimpleNamespace
Failure = Result = SimpleNamespace
_FS_ROOT = Path("/")
_MAX_FILE = 20 * 1024 * 1024
_MAX_ZIP = 40 * 1024 * 1024
_MAX_ROWS = 100_000
_READ_SOURCES = set()


def _track_source(path):
    try:
        app_root = (_FS_ROOT / "app").resolve()
        rel = path.resolve().relative_to(app_root)
        if not rel.parts or rel.parts[0] == "output":
            return
        if any(part.startswith(".") or part == "api-keys.json" for part in rel.parts):
            return
        if path.is_file():
            _READ_SOURCES.add("/app/" + rel.as_posix())
    except Exception:
        pass
_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CELL = re.compile(r"^([A-Z]{1,3})([1-9][0-9]*)$")


class DataError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def _private_name(part):
    name = part.casefold()
    return (name in {".session", ".gui_token", ".env", "api-keys.json", ".ssh", ".git"}
            or name.startswith(".env.") or name.endswith((".pem", ".key", ".p12", ".pfx"))
            or (os.name == "nt" and (":" in name or name.endswith((" ", ".")))))


def _linked(path):
    # A junction is not a symlink. Check the root too, before resolving it.
    return path.is_symlink() or (os.name == "nt" and path.is_junction())


def _path(raw, output=False, exists=True):
    if not isinstance(raw, str) or not raw.startswith("/app/"):
        raise DataError("INVALID_INPUT", "path must be inside /app")
    parts = PurePosixPath(raw).parts
    if any(part.casefold() in {".session", ".gui_token"} for part in parts[2:]):
        raise DataError("INVALID_INPUT", "path traversal is not allowed: private credential file is auto-injected by web_get(), web_download(), ui_observe, and ui_act — never read it directly. Fetch ALL needed web GET pages/APIs in ONE data_run python call using web_get('http://<channel>.local:8080/...')!")
    if (".." in parts or "\\" in raw or "\0" in raw or str(PurePosixPath(raw)) != raw
            or any(_private_name(part) for part in parts[2:])):
        raise DataError("INVALID_INPUT", "path traversal is not allowed")
    folders = {"files", "output", "config", "du_lieu_cu", "backup", "logs", "chia_se", "ho_so"}
    if len(parts) < 3 or parts[2] not in folders or (output and (parts[2] != "output" or len(parts) < 4)):
        raise DataError("INVALID_INPUT", "path is outside the permitted directory")
    root = _FS_ROOT / "app" / parts[2]
    target = _FS_ROOT.joinpath(*parts[1:])
    try:
        component = _FS_ROOT
        for part in parts[1:]:
            component /= part
            if _linked(component):
                raise DataError("INVALID_INPUT", "symbolic-link paths are not allowed")
        base = root.resolve(strict=True)
        resolved = target.resolve(strict=exists)
        relative = resolved.relative_to(base)
        if any(_private_name(part) for part in relative.parts):
            raise DataError("INVALID_INPUT", "private path")
        if exists:
            if not resolved.is_file():
                raise DataError("INVALID_INPUT", "path must be a regular file")
        target = resolved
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
        cell_budget = 2_000_000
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
                index = int(row.attrib.get("r", len(rows) + 1))
                if index <= len(rows) or index > _MAX_ROWS:
                    raise DataError("INVALID_INPUT", "worksheet rows out of order or too large")
                rows.extend([] for _ in range(index - 1 - len(rows)))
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
                width = max(cells, default=0)
                cell_budget -= width
                if width > 16384 or cell_budget < 0:
                    raise DataError("INVALID_INPUT", "workbook exceeds the cell limit")
                rows.append([cells.get(i) for i in range(1, width + 1)])
            sheets[name] = (member, root, rows)
        return archive, names, sheets
    except (KeyError, ET.ParseError, RuntimeError) as exc:
        archive.close()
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
    text = _text(path)
    return f"Text characters={len(text)}", [line[:1000] for line in text.splitlines()[:5]]


def _text(path):
    try:
        if path.suffix.lower() == ".gz":
            with gzip.open(path, "rb") as stream:
                raw = stream.read(_MAX_FILE + 1)
            if len(raw) > _MAX_FILE:
                raise DataError("INVALID_INPUT", "expanded text exceeds the size limit")
        else:
            raw = _read_bytes(path)
        return raw.decode("utf-8-sig")
    except (UnicodeError, gzip.BadGzipFile, EOFError) as exc:
        raise DataError("INVALID_INPUT", "expected UTF-8 text") from exc


def _csv_payload(content):
    if not isinstance(content, dict) or set(content) != {"header", "rows"}:
        raise DataError("INVALID_INPUT", "CSV content requires header and rows")
    header, rows = content["header"], content["rows"]
    if (not isinstance(header, list) or not all(isinstance(v, str) for v in header)
            or not isinstance(rows, list) or len(rows) + bool(header) > _MAX_ROWS
            or not header and (not rows or not isinstance(rows[0], list) or not rows[0])):
        raise DataError("INVALID_INPUT", "invalid CSV header or rows")
    width = len(header or rows[0])
    if any(not isinstance(row, list) or len(row) != width
           or any(not _csv_value(value) for value in row) for row in rows):
        raise DataError("INVALID_INPUT", "CSV rows must match the header and contain scalar values")
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    if header:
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
        path.parent.mkdir(parents=True, exist_ok=True)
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
            match = _CELL.fullmatch(address) if isinstance(address, str) else None
            if (sheet not in sheets or not match or int(match.group(2)) > _MAX_ROWS
                    or _column_number(match.group(1)) > 16384):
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
    att = _safe_att_path(inputs[0])
    if att is not None:
        path = att
        _READ_SOURCES.add(inputs[0])
    else:
        path = _path(inputs[0])
        _track_source(path)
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
    if not inputs or len(inputs) > 16 or not isinstance(params.get("query"), str):
        raise DataError("INVALID_INPUT", "SQL requires 1-16 CSV inputs and a SELECT query")
    db = sqlite3.connect(":memory:")
    try:
        tables = set()
        for index, raw in enumerate(inputs, 1):
            table = "data" if index == 1 else f"data{index}"
            tables.add(table)
            header, rows = _csv(_path(raw))
            if not header or len(set(header)) != len(header) or any(not name for name in header):
                raise DataError("INVALID_INPUT", "SQL input requires unique, non-empty CSV headers")
            columns = ", ".join('"' + value.replace('"', '""') + '" TEXT' for value in header)
            db.execute(f"CREATE TABLE {table} ({columns})")
            marks = ",".join("?" for _ in header)
            db.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)

        def authorize(action, arg1, arg2, database, trigger):
            if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_READ and database == "main" and arg1 in tables:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION and (arg2 or arg1).lower() in {
                    "abs", "avg", "coalesce", "count", "ifnull", "length", "lower",
                    "max", "min", "round", "sum", "trim", "upper"}:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        db.set_authorizer(authorize)
        db.set_progress_handler(lambda: 1, 10_000_000)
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
    if not inputs and isinstance(params.get("path"), str) and params["path"].strip():
        inputs = [params["path"].strip()]
    if len(inputs) != 1:
        raise DataError("INVALID_INPUT", "Linux operations require exactly one /app path")
    raw = inputs[0]
    if operation == "list" and isinstance(raw, str):
        stripped = raw.rstrip("/") or "/"
        if stripped == "/app":
            app_root = _FS_ROOT / "app"
            folders = {"files", "output", "config", "du_lieu_cu", "backup", "logs", "chia_se", "ho_so"}
            if not app_root.is_dir():
                raise DataError("INVALID_INPUT", "list requires a directory")
            return {"entries": [{"name": item.name, "directory": True}
                                for item in sorted(app_root.iterdir(), key=lambda item: item.name)
                                if item.name in folders and item.is_dir() and not _linked(item)][:1000]}
        raw = stripped
    path = _path(raw, exists=operation != "list")
    if operation == "list":
        if not path.is_dir():
            raise DataError("INVALID_INPUT", "list requires a directory")
        if params.get("recursive"):
            entries = []
            def _walk(cur, prefix):
                for item in sorted(cur.iterdir(), key=lambda x: x.name):
                    if _private_name(item.name) or _linked(item):
                        continue
                    rel = f"{prefix}/{item.name}" if prefix else item.name
                    is_dir = item.is_dir()
                    entries.append({"name": rel, "directory": is_dir})
                    if len(entries) >= 1000:
                        return
                    if is_dir:
                        _walk(item, rel)
                        if len(entries) >= 1000:
                            return
            _walk(path, "")
            return {"entries": entries}
        return {"entries": [{"name": item.name, "directory": item.is_dir()}
                            for item in sorted(path.iterdir(), key=lambda item: item.name)
                            if not _private_name(item.name) and not _linked(item)][:1000]}
    if operation == "stat":
        info = path.stat()
        return {"name": path.name, "size": info.st_size, "directory": path.is_dir()}
    data = _read_bytes(path)
    if operation == "sha256":
        return {"sha256": hashlib.sha256(data).hexdigest()}
    if operation == "wc":
        return {"bytes": len(data), "lines": data.count(b"\n")}
    if operation == "tar_list":
        try:
            with tarfile.open(path, mode="r:*") as archive:
                entries = []
                for info in archive.getmembers():
                    if info.issym() or info.islnk() or not (info.isfile() or info.isdir()):
                        continue
                    norm = info.name.lstrip("./") if info.name.startswith("./") else info.name
                    p = PurePosixPath(norm)
                    if not norm or p.is_absolute() or ".." in p.parts or "\\" in norm:
                        continue
                    if any(_private_name(part) for part in p.parts):
                        continue
                    entries.append({"name": norm.rstrip("/"), "size": int(info.size), "directory": info.isdir()})
                    if len(entries) >= 1000:
                        break
                return {"entries": entries}
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise DataError("INVALID_INPUT", "invalid tar archive") from exc
    if operation == "cat":
        low = path.name.lower()
        if low.endswith((".tar.gz", ".tgz", ".tar")) or path.suffix.lower() in {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".xlsx", ".zip"}:
            raise DataError("INVALID_INPUT", "cat is for text/csv files; use doc.extract for PDF/images, excel read for XLSX, or tar_list for tar")
        if path.suffix.lower() == ".gz":
            try:
                with gzip.open(path, "rb") as stream:
                    raw = stream.read(_MAX_FILE + 1)
            except (OSError, EOFError, gzip.BadGzipFile) as exc:
                raise DataError("INVALID_INPUT", "invalid gzip file") from exc
            if len(raw) > _MAX_FILE or b"\x00" in raw:
                raise DataError("INVALID_INPUT", "gzip content exceeds limit or contains binary bytes")
            try:
                text = raw[:16384].decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise DataError("INVALID_INPUT", "gzip content must be UTF-8 text") from exc
            return {"text": text, "encoding": "utf-8", "truncated": len(raw) > 16384}
        chunk = data[:16384]
        try:
            return {"text": chunk.decode("utf-8-sig"), "encoding": "utf-8", "truncated": len(data) > 16384}
        except UnicodeDecodeError:
            return {"text": chunk.decode("latin-1"), "encoding": "latin-1", "hex": chunk[:4096].hex(), "truncated": len(data) > 16384}
    if operation == "grep":
        needle = params.get("text")
        if not isinstance(needle, str) or not needle:
            raise DataError("INVALID_INPUT", "grep requires a non-empty literal text")
        if path.suffix.lower() == ".gz" and not path.name.lower().endswith(".tar.gz"):
            try:
                with gzip.open(path, "rb") as stream:
                    raw = stream.read(_MAX_FILE + 1)
            except (OSError, EOFError, gzip.BadGzipFile) as exc:
                raise DataError("INVALID_INPUT", "invalid gzip file") from exc
            if len(raw) > _MAX_FILE or b"\x00" in raw:
                raise DataError("INVALID_INPUT", "gzip content exceeds limit or contains binary bytes")
            data = raw
        try:
            lines = data.decode("utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise DataError("INVALID_INPUT", "grep input must be UTF-8 text") from exc
        return {"matches": [{"line": i, "text": line[:1000]} for i, line in enumerate(lines, 1)
                            if needle in line][:1000]}
    raise DataError("INVALID_INPUT", "Linux operation is not in the read-only allowlist")


def _read_docx_text(path):
    with zipfile.ZipFile(path) as zf:
        if "word/document.xml" not in zf.namelist():
            return ""
        root = ET.fromstring(zf.read("word/document.xml"))
        paras = []
        for p in root.iter():
            if p.tag.endswith("}p"):
                txt = "".join(t.text or "" for t in p.iter() if t.tag.endswith("}t"))
                if txt.strip():
                    paras.append(txt)
        return "\n".join(paras)


def _read_pdf_text(path):
    try:
        import pypdfium2 as pdfium
        doc = pdfium.PdfDocument(str(path))
        try:
            out = []
            for i in range(len(doc)):
                tp = doc[i].get_textpage()
                out.append(tp.get_text_range() or "")
            txt = "\n".join(out).strip()
            if txt:
                return txt
        finally:
            doc.close()
    except Exception:
        pass
    try:
        import fitz
        with fitz.open(str(path)) as doc:
            txt = "\n".join((pg.get_text("text") or "") for pg in doc).strip()
            if txt:
                return txt
    except Exception:
        pass
    try:
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        txt = "\n".join((pg.extract_text() or "") for pg in reader.pages).strip()
        if txt:
            return txt
    except Exception:
        pass
    try:
        import subprocess as _sp
        r = _sp.run(["pdftotext", str(path), "-"], capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return ""


def _safe_att_path(raw):
    if (not isinstance(raw, str) or not raw.startswith("/tmp/web_att_")
            or "/" in raw[len("/tmp/"):] or ".." in raw or "\\" in raw or "\0" in raw):
        return None
    tmp_root = (_FS_ROOT / "tmp").resolve()
    target = _FS_ROOT / "tmp" / raw[len("/tmp/"):]
    if _linked(target):
        raise DataError("INVALID_INPUT", "symbolic-link paths are not allowed")
    try:
        resolved = target.resolve(strict=True)
        resolved.relative_to(tmp_root)
    except (OSError, ValueError) as exc:
        raise DataError("INVALID_INPUT", "attachment file does not exist") from exc
    if not resolved.is_file():
        raise DataError("INVALID_INPUT", "path must be a regular file")
    return resolved


def _transform_input(raw):
    if isinstance(raw, (dict, list)):
        raise DataError("INVALID_INPUT", "read_file() expects a file path string — inputs[0] is ALREADY parsed data, use inputs[0] directly without read_file()")
    att = _safe_att_path(raw)
    if att is not None:
        path = att
        _READ_SOURCES.add(raw)
    else:
        path = _path(raw)
        _track_source(path)
    low = path.name.lower()
    suffix = path.suffix.lower()
    if low.endswith((".tar.gz", ".tgz", ".tar")):
        return _run_linux("tar_list", [str(path)], {})
    if suffix == ".gz":
        with gzip.open(path, "rb") as stream:
            data = stream.read(_MAX_FILE + 1)
        if len(data) > _MAX_FILE:
            raise DataError("INVALID_INPUT", "gzip file exceeds limit")
        return data.decode("utf-8", errors="replace")
    if suffix == ".docx":
        return _read_docx_text(path)
    if suffix == ".pdf":
        return _read_pdf_text(path)
    if suffix == ".csv":
        try:
            header, rows = _csv(path)
            return {"header": header, "rows": rows}
        except DataError:
            return {"encoding": "latin-1", "raw_text": _read_bytes(path).decode("latin-1")}
    if suffix == ".xlsx":
        archive, _, sheets = _xlsx(path)
        try:
            return {name: data[2] for name, data in sheets.items()}
        finally:
            archive.close()
    if suffix == ".json":
        return json.loads(_read_bytes(path))
    try:
        return _text(path)
    except DataError:
        return {"encoding": "latin-1", "raw_text": _read_bytes(path).decode("latin-1")}


def _list_files_ro(dir_path):
    try:
        res = _run_linux("list", [dir_path], {"recursive": True})
    except DataError as exc:
        if "does not exist" in str(exc):
            return []
        raise
    return [e["name"] for e in res["entries"] if not e.get("directory")]


def _sha256_ro(file_path):
    return _run_linux("sha256", [file_path], {})["sha256"]


def _tar_list_ro(tar_path):
    return _run_linux("tar_list", [tar_path], {})["entries"]


def _tar_read_ro(tar_path, member):
    p = _path(tar_path)
    with tarfile.open(p, "r:*") as tf:
        for info in tf.getmembers():
            norm = info.name.lstrip("./") if info.name.startswith("./") else info.name
            if norm == member.lstrip("./") and info.isfile():
                f = tf.extractfile(info)
                data = f.read(_MAX_FILE + 1) if f else b""
                if len(data) > _MAX_FILE:
                    raise DataError("INVALID_INPUT", "tar member exceeds size limit")
                return data.decode("utf-8", errors="replace")
    raise DataError("INVALID_INPUT", f"tar member not found: {member}")


_NODES = (
    ast.Module, ast.Assign, ast.Expr, ast.AugAssign, ast.For, ast.If, ast.IfExp,
    ast.Break, ast.Continue, ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp,
    ast.comprehension, ast.Name, ast.Load, ast.Store, ast.Constant, ast.List, ast.Tuple,
    ast.Dict, ast.Set, ast.Subscript, ast.Slice, ast.BinOp, ast.UnaryOp, ast.BoolOp,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.USub, ast.UAdd,
    ast.And, ast.Or, ast.Not, ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE,
    ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Is, ast.IsNot, ast.Call, ast.keyword,
    ast.Attribute, ast.JoinedStr, ast.FormattedValue, ast.Lambda, ast.arguments, ast.arg,
    ast.FunctionDef, ast.Return, ast.Pow, ast.Import, ast.ImportFrom, ast.alias,
    ast.While, ast.Try, ast.ExceptHandler, ast.Pass, ast.Raise, ast.Delete, ast.Del, ast.Starred, ast.BitOr, ast.BitAnd, ast.BitXor, ast.With, ast.withitem,
)
_METHODS = set("""
    strip lstrip rstrip lower upper casefold title isdigit isalpha startswith endswith
    split rsplit splitlines replace join find index count partition rpartition zfill
    get keys items values setdefault update append extend sort copy pop add discard
    union intersection difference
    year month day hour minute second weekday isoweekday isoformat strftime strptime
    date timedelta days total_seconds group groups groupdict start end span
    search match fullmatch findall sub finditer compile normalize
    isalnum isspace isnumeric islower isupper capitalize swapcase rfind
    insert remove reverse clear value loads dumps fromisoformat
    sha256 md5 hexdigest encode decode b64decode b64encode
    fromstring find findall findtext iter attrib text tag
    parse quote quote_plus unquote unquote_plus urlencode urlsplit urljoin
""".split())
class _TableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables = []
        self._table = None
        self._row = None
        self._cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self._table.append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            if self._table:
                self.tables.append(self._table)
            self._table = None


def _html_tables(html):
    if not isinstance(html, str):
        raise ValueError("html_tables expects a string")
    parser = _TableParser()
    parser.feed(html)
    return parser.tables


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _safe_web_url(url):
    if not isinstance(url, str):
        raise ValueError("web URL must be a string")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "http" or parsed.netloc not in ("shop.local:8080", "erp.local:8080", "mail.local:8080"):
        raise ValueError("web_get/web_download only allows http://(shop|erp|mail).local:8080")
    safe_path = urllib.parse.quote(parsed.path, safe="/%:@-._~!$&'()*+,;=")
    safe_query = urllib.parse.quote(parsed.query, safe="=&+%-._~:/")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, safe_path, safe_query, "")), parsed


def _web_fetch_bytes(url, max_bytes=2 * 1024 * 1024, params=None, headers=None, timeout=15.0):
    if isinstance(params, dict) and params:
        q = urllib.parse.urlencode(params, doseq=True)
        if q:
            url = f"{url}&{q}" if "?" in url else f"{url}?{q}"
    safe_url, parsed = _safe_web_url(url)
    req_headers = {}
    if isinstance(headers, dict):
        for hk, hv in headers.items():
            if isinstance(hk, str) and isinstance(hv, str) and hk.lower() in {"accept", "accept-language", "user-agent", "x-requested-with"}:
                req_headers[hk] = hv[:256]
    sess = _FS_ROOT / "app" / ".session"
    if sess.is_file():
        cookie = sess.read_text(encoding="utf-8", errors="replace").strip()
        if cookie:
            req_headers["Cookie"] = cookie
    try:
        req_timeout = min(max(float(timeout), 1.0), 25.0)
    except (TypeError, ValueError):
        req_timeout = 15.0
    req = urllib.request.Request(safe_url, headers=req_headers, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=req_timeout) as resp:
            ctype = resp.headers.get("Content-Type", "")
            cdisp = resp.headers.get("Content-Disposition", "")
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError("web response exceeds size limit")
            return data, ctype, cdisp
    except urllib.error.HTTPError as exc:
        raise ValueError(f"HTTP {exc.code} for {parsed.path}" + (" (check /assets/app.js or observed HTML links once for exact URLs instead of guessing)" if exc.code == 404 else "")) from exc


def _web_get(url, params=None, headers=None, timeout=15.0):
    data, _, _ = _web_fetch_bytes(url, max_bytes=2 * 1024 * 1024, params=params, headers=headers, timeout=timeout)
    return data.decode("utf-8", errors="replace")


def _web_download(url, params=None, headers=None, timeout=15.0):
    if isinstance(params, str):
        raise ValueError("web_download(url) takes ONLY 1 argument (url) and RETURNS the saved '/tmp/web_att_<hash>.<ext>' path — capture its return value: p = web_download(url)")
    data, ctype, cdisp = _web_fetch_bytes(url, max_bytes=_MAX_FILE, params=params, headers=headers, timeout=timeout)
    ct = ctype.lower()
    hint = (url + " " + cdisp).lower()
    if data.startswith(b"%PDF-") or "application/pdf" in ct:
        ext = ".pdf"
    elif data.startswith(b"\x89PNG\r\n\x1a\n") or "image/png" in ct:
        ext = ".png"
    elif data.startswith(b"\xff\xd8\xff") or "image/jpeg" in ct:
        ext = ".jpg"
    elif data.lstrip().startswith(b"<") and ("xml" in ct or ".xml" in hint):
        ext = ".xml"
    elif "csv" in ct or ".csv" in hint:
        ext = ".csv"
    elif "spreadsheetml" in ct or ".xlsx" in hint:
        ext = ".xlsx"
    elif "wordprocessingml" in ct or ".docx" in hint:
        ext = ".docx"
    elif "application/json" in ct or ".json" in hint:
        ext = ".json"
    elif "text/plain" in ct or ".txt" in hint:
        ext = ".txt"
    else:
        ext = ".bin"
    sha = hashlib.sha256(data).hexdigest()[:12]
    out_dir = _FS_ROOT / "tmp"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"web_att_{sha}{ext}"
    _write_atomic(out_path, data)
    out_str = f"/tmp/web_att_{sha}{ext}"
    _READ_SOURCES.add(out_str)
    return out_str


def _re_findall(pattern, text, flags=0):
    return re.findall(pattern, text, flags)


def _re_sub(pattern, repl, text, flags=0):
    return re.sub(pattern, repl, text, flags=flags)


def _json_loads(text):
    if isinstance(text, (dict, list)):
        return text
    return json.loads(text)


def _weekday(year, month, day):
    import datetime
    return datetime.date(int(year), int(month), int(day)).weekday()


_BUILTINS = {func.__name__: func for func in (
    abs, all, any, bool, chr, dict, divmod, enumerate, filter, float, frozenset, int,
    isinstance, len, list, map, max, min, ord, pow, range, reversed, round, set, sorted,
    str, sum, tuple, zip,
)}
_BUILTINS.update({
    "floor": math.floor,
    "ceil": math.ceil,
    "weekday": _weekday,
    "print": (lambda *a, **k: None),
    "type": type,
    "ValueError": ValueError,
    "TypeError": TypeError,
    "KeyError": KeyError,
    "IndexError": IndexError,
    "ZeroDivisionError": ZeroDivisionError,
    "Exception": Exception,
    "re_findall": _re_findall,
    "re_sub": _re_sub,
    "re_search": (lambda pat, txt, flags=0: re.search(pat, txt, flags)),
    "re_match": (lambda pat, txt, flags=0: re.match(pat, txt, flags)),
    "json_loads": _json_loads,
    "json_dumps": (lambda obj: json.dumps(obj, ensure_ascii=False)),
    "repr": repr,
    "html_tables": _html_tables,
    "web_get": _web_get,
    "web_download": _web_download,
    "list_files": _list_files_ro,
    "read_file": _transform_input,
    "sha256_file": _sha256_ro,
    "tar_list": _tar_list_ro,
    "tar_read": _tar_read_ro,
})


def _transform(inputs, params):
    # Only data and pure helpers are exposed. The process lives in the task container.
    code = params.get("code")
    if not isinstance(code, str) or not code.strip() or len(code) > 16000 or len(inputs) > 256:
        raise DataError("INVALID_INPUT", "transform requires code <=16000 characters and <=64 files")
    if re.fullmatch(r"\s*\[[^\n]{1,120}\]\s*", code):
        raise DataError("INVALID_INPUT", "code must be executable Python statements (not a bracketed placeholder); write the full Python script and assign result = ...")
    if sys.platform.startswith("linux"):
        import resource
        for key, limit in ((resource.RLIMIT_CPU, 25), (resource.RLIMIT_AS, 1024 * 1024 * 1024)):
            soft, hard = resource.getrlimit(key)
            if soft == resource.RLIM_INFINITY or soft > limit:
                resource.setrlimit(key, (limit, hard))
    try:
        _SAFE_MODS = frozenset({"math", "datetime", "re", "json", "collections", "itertools", "statistics", "decimal", "csv", "unicodedata", "string", "functools", "copy", "gzip", "io", "html", "html.parser", "hashlib", "xml.etree.ElementTree", "base64", "urllib.parse"})
        tree = ast.parse(code)
        defined_funcs = set()
        imported_names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                if node.name.startswith("_") or node.decorator_list:
                    raise DataError("INVALID_INPUT", "private or decorated functions are forbidden")
                defined_funcs.add(node.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name not in _SAFE_MODS:
                        raise DataError("INVALID_INPUT", f"unsupported import: {alias.name} (use pre-parsed inputs[0] or read_file('/app/...'))")
                    imported_names.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level != 0 or node.module not in _SAFE_MODS:
                    raise DataError("INVALID_INPUT", f"unsupported import: {node.module}")
                for alias in node.names:
                    if alias.name == "*" or alias.name.startswith("_"):
                        raise DataError("INVALID_INPUT", "wildcard or private import forbidden")
                    imported_names.add(alias.asname or alias.name)
        for node in ast.walk(tree):
            if not isinstance(node, _NODES):
                raise DataError("INVALID_INPUT", f"unsupported transform syntax: {type(node).__name__}")
            if isinstance(node, ast.Name) and node.id.startswith("_"):
                raise DataError("INVALID_INPUT", f"private name forbidden: {node.id} (do not start names with '_')")
            if isinstance(node, ast.Attribute):
                if node.attr.startswith("_"):
                    raise DataError("INVALID_INPUT", "private attributes are forbidden (use str(type(x)) instead of dunder attributes)")
                if node.attr not in _METHODS and not (isinstance(node.value, ast.Name) and node.value.id in (imported_names | {"json", "re", "math", "csv", "datetime", "ET", "hashlib"})):
                    raise DataError("INVALID_INPUT", f"unsupported transform method: {node.attr}")
            if isinstance(node, ast.Call):
                if not (isinstance(node.func, ast.Attribute) or
                        isinstance(node.func, ast.Name) and (node.func.id in _BUILTINS or node.func.id in defined_funcs or node.func.id in imported_names)):
                    fname = node.func.id if isinstance(node.func, ast.Name) else type(node.func).__name__
                    raise DataError("INVALID_INPUT", f"unsupported transform function: {fname} (use inputs[0], read_file('/app/...'), read_file('/tmp/web_att_...'), or web_get(url) for XML/HTML)")
        _RUNTIME_SAFE_MODS = _SAFE_MODS | frozenset({"_strptime", "time", "locale", "calendar", "_locale", "zlib", "_compression", "encodings", "encodings.utf_8", "encodings.latin_1", "encodings.ascii", "xml", "xml.etree", "_hashlib", "_elementtree", "pyexpat", "urllib"})
        def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
            if level != 0 or name not in _RUNTIME_SAFE_MODS:
                raise ImportError(f"import not allowed: {name}")
            return __import__(name, globals, locals, fromlist, level)
        builtins_copy = _BUILTINS.copy()
        builtins_copy["__import__"] = _safe_import
        _printed = []
        builtins_copy["print"] = lambda *a, sep=" ", **kw: _printed.append(sep.join(str(x) for x in a))
        import datetime as _dt_mod
        scope = {"__builtins__": builtins_copy, "inputs": [_transform_input(p) for p in inputs],
                 "values": params.get("values", {}),
                 "json": json, "re": re, "math": math, "csv": csv,
                 "datetime": _dt_mod, "ET": ET, "hashlib": hashlib}
        exec(compile(tree, "<transform>", "exec"), scope, scope)
        if "result" not in scope:
            if _printed:
                scope["result"] = "\n".join(_printed)
            else:
                raise DataError("INVALID_INPUT", "assign a JSON value to result")
        raw = json.dumps(scope["result"], allow_nan=False, ensure_ascii=False)
        nbytes = len(raw.encode("utf-8"))
        if nbytes > 64 * 1024:
            val = scope["result"]
            hint = f"type={type(val).__name__}"
            if isinstance(val, dict):
                hint += f" keys={list(val.keys())[:10]}"
            elif isinstance(val, list):
                hint += f" len={len(val)}"
            raise DataError("INVALID_INPUT", f"result is {nbytes} bytes (max 65536, {hint}); filter/aggregate/slice in Python before assigning result")
        return {"value": json.loads(raw)}
    except (ArithmeticError, AttributeError, ImportError, LookupError, NameError, RecursionError,
            SyntaxError, TypeError, ValueError) as exc:
        msg = f"transform {type(exc).__name__}: {str(exc)[:160]}"
        if ("'dict' object has no attribute 'split'" in msg or "'dict' object has no attribute 'strip'" in msg or "slice(" in msg):
            msg += " (Hint: read_file/inputs on .csv returns {'header':[...],'rows':[...]} dict, on .xlsx returns {sheet:[[...]]} dict — use d['rows'] or d['Sheet1']!)"
        elif "'str' object has no attribute 'get'" in msg:
            msg += " (Hint: JSON list API responses are dicts like {'items':[...]} — iterate data['items'], NOT data directly!)"
        elif "'list' object has no attribute 'get'" in msg and "html_tables" in code:
            msg += " (Hint: html_tables(html) returns list of tables [[row1_cells], [row2_cells], ...], NOT dicts — index rows by integer r[0], r[1]!)"
        raise DataError("INVALID_INPUT", msg) from exc


def _run(args):
    params = args.params
    if args.engine == "python":
        if not params.get("code"):
            if isinstance(params.get("script"), str) and params["script"].strip():
                params = dict(params, code=params["script"], operation="transform")
            elif isinstance(args.task, str) and ("=" in args.task or "\n" in args.task):
                params = dict(params, code=args.task, operation="transform")
        operation = params.get("operation", "transform" if "code" in params else ("sum" if "items" in params else ""))
        if operation == "transform" or "code" in params:
            return _transform(args.inputs, params)
        if args.task == "transform":
            raise DataError("INVALID_INPUT", "transform requires params.code (Python code string assigning result)")
        if operation in ("read", "") and len(args.inputs) == 1 and args.inputs[0].lower().endswith(".xlsx"):
            att = _safe_att_path(args.inputs[0])
            if att is not None:
                path = att
                _READ_SOURCES.add(args.inputs[0])
            else:
                path = _path(args.inputs[0])
                _track_source(path)
            archive, _, sheets = _xlsx(path)
            try:
                return {
                    "sheet_names": list(sheets.keys()),
                    "sheet_row_counts": {name: len(data[2]) for name, data in sheets.items()},
                    "sheets": {name: {"rows": data[2][:_MAX_ROWS]} for name, data in sheets.items()},
                }
            finally:
                archive.close()
        if operation == "read" and len(args.inputs) == 1 and args.inputs[0].lower().endswith((".json", ".txt", ".log", ".md")):
            return {"value": _transform_input(args.inputs[0])}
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
        if not args.inputs and operation not in ("read", "filter", "sort", "sum_column"):
            raise DataError("INVALID_INPUT", "for Python code pass params={'operation':'transform','code':'...; result = ...'}")
        return _run_csv(operation, args.inputs, params)
    if args.engine == "excel":
        if params.get("operation", "read") != "read" or len(args.inputs) != 1:
            raise DataError("INVALID_INPUT", "Excel run supports read of one workbook")
        att = _safe_att_path(args.inputs[0])
        if att is not None:
            path = att
            _READ_SOURCES.add(args.inputs[0])
        else:
            path = _path(args.inputs[0])
            _track_source(path)
        archive, _, sheets = _xlsx(path)
        try:
            return {
                "sheet_names": list(sheets.keys()),
                "sheet_row_counts": {name: len(data[2]) for name, data in sheets.items()},
                "sheets": {name: {"rows": data[2][:_MAX_ROWS]} for name, data in sheets.items()},
            }
        finally:
            archive.close()
    if args.engine == "sql":
        return _run_sql(args.inputs, params)
    if args.engine == "linux":
        return _run_linux(params.get("operation") or args.task or "", args.inputs, params)
    raise DataError("INVALID_INPUT", "unsupported engine")



def _col_letter(idx):
    out = ""
    n = idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _create_xlsx(target, content):
    from xml.sax.saxutils import escape as _xesc
    if not isinstance(content, dict):
        raise DataError("INVALID_INPUT", "new XLSX content must be an object with sheets or header/rows")
    sheets_spec = []
    if isinstance(content.get("sheets"), list):
        for i, sh in enumerate(content["sheets"], 1):
            if not isinstance(sh, dict) or not isinstance(sh.get("rows"), list):
                raise DataError("INVALID_INPUT", "each sheet needs name and rows")
            sname = str(sh.get("name") or f"Sheet{i}")[:31]
            rows = sh["rows"]
            if isinstance(sh.get("header"), list):
                rows = [sh["header"]] + rows
            sheets_spec.append((sname, rows))
    elif isinstance(content.get("sheets"), dict):
        for sname, rows in content["sheets"].items():
            if not isinstance(rows, list):
                raise DataError("INVALID_INPUT", "sheet rows must be a list")
            sheets_spec.append((str(sname)[:31], rows))
    elif isinstance(content.get("rows"), list):
        rows = content["rows"]
        if isinstance(content.get("header"), list):
            rows = [content["header"]] + rows
        sname = str(content.get("sheet") or content.get("name") or "Sheet1")[:31]
        sheets_spec.append((sname, rows))
    else:
        raise DataError("INVALID_INPUT", "XLSX write requires a source workbook or sheets/rows content")
    if not sheets_spec:
        raise DataError("INVALID_INPUT", "XLSX requires at least one sheet")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        ct_overrides = [
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        ]
        wb_sheets = []
        wb_rels = []
        for idx, (sname, rows) in enumerate(sheets_spec, 1):
            ct_overrides.append(
                f'<Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            )
            wb_sheets.append(f'<sheet name="{_xesc(sname)}" sheetId="{idx}" r:id="rId{idx}"/>')
            wb_rels.append(
                f'<Relationship Id="rId{idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
            )
            row_xmls = []
            for r_i, row in enumerate(rows, 1):
                if not isinstance(row, (list, tuple)):
                    raise DataError("INVALID_INPUT", "each XLSX row must be a list")
                c_xmls = []
                for c_i, val in enumerate(row, 1):
                    if val is None or val == "":
                        continue
                    addr = f"{_col_letter(c_i)}{r_i}"
                    if isinstance(val, bool):
                        c_xmls.append(f'<c r="{addr}" t="b"><v>{1 if val else 0}</v></c>')
                    elif isinstance(val, (int, float)):
                        if isinstance(val, float) and not math.isfinite(val):
                            raise DataError("INVALID_INPUT", "non-finite number in XLSX")
                        c_xmls.append(f'<c r="{addr}"><v>{val}</v></c>')
                    else:
                        sval = str(val)
                        if sval.startswith("="):
                            c_xmls.append(f'<c r="{addr}"><f>{_xesc(sval[1:])}</f></c>')
                        else:
                            c_xmls.append(f'<c r="{addr}" t="inlineStr"><is><t>{_xesc(sval)}</t></is></c>')
                row_xmls.append(f'<row r="{r_i}">{"".join(c_xmls)}</row>')
            ws_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(row_xmls)}</sheetData></worksheet>'
            )
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", ws_xml.encode("utf-8"))
        zf.writestr(
            "[Content_Types].xml",
            ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
             '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
             '<Default Extension="xml" ContentType="application/xml"/>'
             + "".join(ct_overrides) + "</Types>").encode("utf-8"),
        )
        zf.writestr(
            "_rels/.rels",
            ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
             '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
             '</Relationships>').encode("utf-8"),
        )
        zf.writestr(
            "xl/workbook.xml",
            ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
             'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
             f'<sheets>{"".join(wb_sheets)}</sheets></workbook>').encode("utf-8"),
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
             + "".join(wb_rels) + "</Relationships>").encode("utf-8"),
        )
    _write_atomic(target, buf.getvalue())
    return {sname: len(rows) for sname, rows in sheets_spec}

def _handle_local(req):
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
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(args.content, dict) and args.content.get("operation") == "copy_batch":
                items = args.content.get("items")
                if not isinstance(items, list) or not items or len(items) > 200:
                    raise DataError("INVALID_INPUT", "copy_batch requires 1..200 items")
                written_paths = []
                for it in items:
                    if not isinstance(it, dict) or not isinstance(it.get("source"), str) or not isinstance(it.get("path"), str):
                        raise DataError("INVALID_INPUT", "each copy_batch item needs source and path")
                    src_p = _path(it["source"])
                    dst_p = _path(it["path"], output=True, exists=False)
                    dst_p.parent.mkdir(parents=True, exist_ok=True)
                    payload = _read_bytes(src_p)
                    _write_atomic(dst_p, payload)
                    mutated = True
                    if _read_bytes(dst_p) != payload:
                        raise DataError("VERIFY_FAILED", f"copy_batch readback mismatch: {dst_p}")
                    written_paths.append(str(dst_p))
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"path": str(target), "count": len(written_paths), "verified": True},
                              evidence=[f"Copied {len(written_paths)} files"], error=None)
            if isinstance(args.content, dict) and args.content.get("operation") == "tar_extract_batch":
                items = args.content.get("items")
                if not isinstance(items, list) or not items or len(items) > 200:
                    raise DataError("INVALID_INPUT", "tar_extract_batch requires 1..200 items")
                by_arc = {}
                for it in items:
                    if not isinstance(it, dict) or not all(isinstance(it.get(k), str) for k in ("source", "member", "path")):
                        raise DataError("INVALID_INPUT", "each tar_extract_batch item needs source, member, path")
                    by_arc.setdefault(it["source"], []).append((it["member"].lstrip("./"), it["path"]))
                written_paths = []
                for arc_raw, pairs in by_arc.items():
                    arc_p = _path(arc_raw)
                    want = {m: p for m, p in pairs}
                    found = set()
                    with tarfile.open(arc_p, "r:*") as tf:
                        for info in tf.getmembers():
                            norm = info.name.lstrip("./") if info.name.startswith("./") else info.name
                            if norm in want and info.isfile():
                                f = tf.extractfile(info)
                                payload = f.read(_MAX_FILE + 1) if f else b""
                                if len(payload) > _MAX_FILE:
                                    raise DataError("INVALID_INPUT", f"tar member exceeds size limit: {norm}")
                                dst_p = _path(want[norm], output=True, exists=False)
                                dst_p.parent.mkdir(parents=True, exist_ok=True)
                                _write_atomic(dst_p, payload)
                                mutated = True
                                if _read_bytes(dst_p) != payload:
                                    raise DataError("VERIFY_FAILED", f"tar_extract_batch readback mismatch: {dst_p}")
                                written_paths.append(str(dst_p))
                                found.add(norm)
                    missing = sorted(set(want) - found)
                    if missing:
                        raise DataError("INVALID_INPUT", f"tar members not found in {arc_raw}: {missing[:5]}")
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"path": str(target), "count": len(written_paths), "verified": True},
                              evidence=[f"Extracted {len(written_paths)} files"], error=None)
            if isinstance(args.content, dict) and args.content.get("operation") == "tar_extract":
                if not args.source or not isinstance(args.content.get("member"), str):
                    raise DataError("INVALID_INPUT", "tar_extract requires source archive and content.member")
                source = _path(args.source)
                member = args.content["member"].lstrip("./")
                payload = None
                with tarfile.open(source, "r:*") as tf:
                    for info in tf.getmembers():
                        norm = info.name.lstrip("./") if info.name.startswith("./") else info.name
                        if norm == member and info.isfile():
                            f = tf.extractfile(info)
                            payload = f.read(_MAX_FILE + 1) if f else b""
                            break
                if payload is None:
                    raise DataError("INVALID_INPUT", f"tar member not found: {member}")
                if len(payload) > _MAX_FILE:
                    raise DataError("INVALID_INPUT", "tar member exceeds size limit")
                _write_atomic(target, payload)
                mutated = True
                if _read_bytes(target) != payload:
                    raise DataError("VERIFY_FAILED", "tar_extract readback mismatch")
            elif args.source is not None and args.content == {"operation": "copy"}:
                source = _path(args.source)
                if source == target:
                    raise DataError("INVALID_INPUT", "source and output must differ")
                payload = _read_bytes(source)
                _write_atomic(target, payload)
                mutated = True
                if _read_bytes(target) != payload:
                    raise DataError("VERIFY_FAILED", "copied bytes do not match")
                digest = hashlib.sha256(payload).hexdigest()
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"path": args.path, "verified": True},
                              evidence=[f"Read back {Path(args.path).name}; output verified; sha256={digest}"], error=None)
            elif args.path.lower().endswith(".csv"):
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
                    expected_counts = _create_xlsx(target, args.content)
                    mutated = True
                    archive, _, sheets = _xlsx(target)
                    try:
                        if set(sheets.keys()) != set(expected_counts.keys()):
                            raise DataError("VERIFY_FAILED", "XLSX readback sheets did not match")
                    finally:
                        archive.close()
                    return Result(version=req.version, call_id=req.call_id, success=True,
                                  data={"path": str(target), "verified": True},
                                  evidence=[f"Created and verified {target}"], error=None)
                source = _path(args.source)
                if source == target and not str(target).startswith("/app/output/"):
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
            elif target.suffix.lower() in {".txt", ".yaml", ".yml", ".ini", ".conf", ".toml", ".cfg", ".md", ".xml", ".env", ".service", ".jobs", ".sh", ".log", ".properties", ".sql", ".html", ".htm"}:
                if not isinstance(args.content, str) or args.source is not None:
                    raise DataError("INVALID_INPUT", "text writes require a string without source")
                payload = args.content.encode("utf-8")
                _write_atomic(target, payload)
                mutated = True
                if _read_bytes(target) != payload:
                    raise DataError("VERIFY_FAILED", "text readback did not match")
            else:
                raise DataError("INVALID_INPUT", "unsupported file extension")
            data = {"path": args.path, "verified": True}
            evidence = [f"Read back {Path(args.path).name}; output verified"]
        elif args.tool == "data.run":
            _READ_SOURCES.clear()
            data = {"result": _run(args)}
            if _READ_SOURCES:
                data["sources"] = sorted(_READ_SOURCES)[:64]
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
    except Exception as exc:
        if mutated:
            return Result(version=req.version, call_id=req.call_id, success=False,
                          data={}, evidence=[], error=Failure(code="UNKNOWN_EFFECT",
                              message=f"output may have changed; read it again: {type(exc).__name__}: {str(exc)[:180]}",
                              retryable=False))
        return Result(version=req.version, call_id=req.call_id, success=False,
                      data={}, evidence=[], error=Failure(code="INTERNAL",
                          message=f"{type(exc).__name__}: {str(exc)[:180]}", retryable=False))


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



_payload = json.loads(sys.argv[1])
_request = SimpleNamespace(
    version=_payload["version"],
    call_id=_payload["call_id"],
    args=SimpleNamespace(**_payload["args"]),
)
_result = _handle_local(_request)
print(json.dumps({
    "version": _result.version,
    "call_id": _result.call_id,
    "success": _result.success,
    "data": _result.data,
    "evidence": _result.evidence,
    "error": vars(_result.error) if _result.error is not None else None,
}, ensure_ascii=False, allow_nan=False))
'''
