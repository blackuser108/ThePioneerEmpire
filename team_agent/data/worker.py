"""Python source shipped to the task. No runtime host file access."""

WORKER = r'''
import ast
import csv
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
import xml.etree.ElementTree as ET
import zipfile
from types import SimpleNamespace
Failure = Result = SimpleNamespace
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


def _transform_input(raw):
    path = _path(raw)
    suffix = path.suffix.lower()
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
)
_METHODS = set("""
    strip lstrip rstrip lower upper casefold title isdigit isalpha startswith endswith
    split rsplit splitlines replace join find index count partition rpartition zfill
    get keys items values setdefault update append extend sort copy pop add discard
    union intersection difference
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


def _web_get(url):
    if not isinstance(url, str):
        raise ValueError("web_get expects a URL string")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "http" or parsed.netloc not in ("shop.local:8080", "erp.local:8080", "mail.local:8080"):
        raise ValueError("web_get only allows http://(shop|erp|mail).local:8080")
    headers = {}
    sess = _FS_ROOT / "app" / ".session"
    if sess.is_file():
        cookie = sess.read_text(encoding="utf-8", errors="replace").strip()
        if cookie:
            headers["Cookie"] = cookie
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=10.0) as resp:
            data = resp.read(2 * 1024 * 1024)
            return data.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise ValueError(f"HTTP {exc.code} for {parsed.path}") from exc


def _re_findall(pattern, text):
    return re.findall(pattern, text)


def _re_sub(pattern, repl, text):
    return re.sub(pattern, repl, text)


def _json_loads(text):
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
    "re_findall": _re_findall,
    "re_sub": _re_sub,
    "json_loads": _json_loads,
    "html_tables": _html_tables,
    "web_get": _web_get,
})


def _transform(inputs, params):
    # Only data and pure helpers are exposed. The process lives in the task container.
    code = params.get("code")
    if not isinstance(code, str) or not code.strip() or len(code) > 16000 or len(inputs) > 64:
        raise DataError("INVALID_INPUT", "transform requires code <=16000 characters and <=64 files")
    if sys.platform.startswith("linux"):
        import resource
        for key, limit in ((resource.RLIMIT_CPU, 10), (resource.RLIMIT_AS, 512 * 1024 * 1024)):
            soft, hard = resource.getrlimit(key)
            if soft == resource.RLIM_INFINITY or soft > limit:
                resource.setrlimit(key, (limit, hard))
    try:
        _SAFE_MODS = frozenset({"math", "datetime", "re", "json", "collections", "itertools", "statistics", "decimal"})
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
                        raise DataError("INVALID_INPUT", f"unsupported import: {alias.name}")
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
                raise DataError("INVALID_INPUT", "private names are forbidden")
            if isinstance(node, ast.Attribute):
                if node.attr.startswith("_"):
                    raise DataError("INVALID_INPUT", "private attributes are forbidden")
                if node.attr not in _METHODS and not (isinstance(node.value, ast.Name) and node.value.id in imported_names):
                    raise DataError("INVALID_INPUT", f"unsupported transform method: {node.attr}")
            if isinstance(node, ast.Call):
                if not (isinstance(node.func, ast.Attribute) or
                        isinstance(node.func, ast.Name) and (node.func.id in _BUILTINS or node.func.id in defined_funcs or node.func.id in imported_names)):
                    fname = node.func.id if isinstance(node.func, ast.Name) else type(node.func).__name__
                    raise DataError("INVALID_INPUT", f"unsupported transform function: {fname}")
        def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
            if level != 0 or name not in _SAFE_MODS:
                raise ImportError(f"import not allowed: {name}")
            return __import__(name, globals, locals, fromlist, level)
        builtins_copy = _BUILTINS.copy()
        builtins_copy["__import__"] = _safe_import
        scope = {"__builtins__": builtins_copy, "inputs": [_transform_input(p) for p in inputs],
                 "values": params.get("values", {})}
        exec(compile(tree, "<transform>", "exec"), scope, scope)
        if "result" not in scope:
            raise DataError("INVALID_INPUT", "assign a JSON value to result")
        raw = json.dumps(scope["result"], allow_nan=False, ensure_ascii=False)
        if len(raw.encode("utf-8")) > 32 * 1024:
            raise DataError("INVALID_INPUT", "result exceeds 32 KiB; parse with html_tables/re_findall and aggregate or slice inside code before assigning result")
        return {"value": json.loads(raw)}
    except (ArithmeticError, AttributeError, LookupError, NameError, RecursionError,
            SyntaxError, TypeError, ValueError) as exc:
        raise DataError("INVALID_INPUT", f"transform {type(exc).__name__}: {str(exc)[:160]}") from exc


def _run(args):
    params = args.params
    if args.engine == "python":
        operation = params.get("operation", "sum" if "items" in params else "")
        if operation == "transform":
            return _transform(args.inputs, params)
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
        return _run_linux(params.get("operation") or args.task or "", args.inputs, params)
    raise DataError("INVALID_INPUT", "unsupported engine")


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
            if args.source is not None and args.content == {"operation": "copy"}:
                source = _path(args.source)
                if source == target:
                    raise DataError("INVALID_INPUT", "source and output must differ")
                payload = _read_bytes(source)
                _write_atomic(target, payload)
                mutated = True
                if _read_bytes(target) != payload:
                    raise DataError("VERIFY_FAILED", "copied bytes do not match")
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
            elif target.suffix.lower() in {".txt", ".yaml", ".yml", ".ini", ".conf", ".toml", ".cfg", ".md", ".xml"}:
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
