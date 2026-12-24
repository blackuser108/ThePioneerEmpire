"""CSV migration with a supplied Vietnamese encoding table and approval ledger."""
import base64
import csv
from datetime import date, datetime
import io
import json
import re
import shlex
import unicodedata
from uuid import uuid4

from .doc.reader import READER


_INPUTS = r"""
from pathlib import Path
from base64 import b64encode
import json
root = Path("/app")
def read(p):
    if (p.resolve(strict=True) != p or not p.is_file() or p.stat().st_size > 1000000
            or p.name.startswith(".") or p.name == "api-keys.json"):
        raise ValueError("invalid input")
    return p.read_bytes()
files = root / "files"
paths = sorted((root/"du_lieu_cu").glob("*.csv"))
if not 1 <= len(paths) <= 100 or sum(p.stat().st_size for p in paths) > 2000000:
    raise ValueError("invalid input size")
tables = {p.name: b64encode(read(p)).decode() for p in paths}
inputs = {name: read(files/name).decode("utf-8-sig") for name in
          ("mau_nhap.csv", "huong_dan_chuyen_doi.txt", "phieu_hieu_chinh.csv", "so_duyet.csv")}
print(json.dumps([tables, inputs]))
"""


def mapping_tables(text):
    # Some PDF readers omit spaces or insert newlines in the middle of a hex pair.
    compact = re.sub(r"\s+", "", unicodedata.normalize("NFC", text))
    parts = re.split(r"TCVN3\(TCVN5712\)|VNI-Windows\(.*?\)|VISCII|CP1258", compact)
    tables = {}
    for name, section in zip(("TCVN3", "VNI", "VISCII", "CP1258"), parts[-4:]):
        entries = re.findall(r"([0-9a-fA-F]{2}(?:[0-9a-fA-F]{2})?)=(.)", section)
        table = {bytes.fromhex(k): v for k, v in entries}
        if len(table) < 130 or len(set(table.values())) != len(table):
            raise ValueError("incomplete mapping table")
        tables[name] = table
    if len(tables) != 4:
        raise ValueError("missing encoding")
    return tables


def decode(raw, table):
    out = []
    i = 0
    while i < len(raw):
        pair = raw[i:i+2]
        if len(pair) == 2 and pair in table:
            out.append(table[pair])
            i += 2
        elif raw[i:i+1] in table:
            out.append(table[raw[i:i+1]])
            i += 1
        elif 32 <= raw[i] < 127 or raw[i] == 9:
            out.append(chr(raw[i]))
            i += 1
        else:
            return None
    return unicodedata.normalize("NFC", "".join(out))


def _penalty(line):
    if line is None:
        return 100
    # Prefer normal Vietnamese casing, one tone per syllable and valid codas.
    cost = 0
    for word in re.findall(r"[^\W\d_]+", line):
        if word.isascii():
            continue
        if not (word.islower() or word.istitle() or word.isupper()):
            cost += 8
        nfd = unicodedata.normalize("NFD", word.lower())
        tones = sum(c in "\u0300\u0301\u0303\u0309\u0323" for c in nfd)
        cost += 4 * max(0, tones - 1)
        plain = "".join(c for c in nfd if c.isalpha())
        if not re.fullmatch(r"[^aeiouy]*[aeiouy]+(?:ch|ng|nh|[cmnpt])?", plain):
            cost += 4
        if any(s in word.lower() for s in ("ưô", "ơư", "ưaê", "ăơ", "ưâ")):
            cost += 2
    return cost


def _date(s):
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def convert(sources, tables, inputs, cutoff, priority):
    header = next(csv.reader(io.StringIO(inputs["mau_nhap.csv"])))
    records, rejected = {}, []
    for name, data in sorted(sources.items()):
        lines = data.rstrip(b"\n").split(b"\n")
        fields = next(csv.reader([lines[0].decode("utf-8-sig").rstrip("\r")]))
        if set(fields) != set(header) or len(fields) != len(header):
            raise ValueError("unknown migration schema")
        candidates = [[decode(line.rstrip(b"\r"), table) for line in lines[1:]]
                      for table in tables.values()]
        best = min(candidates, key=lambda lines: sum(map(_penalty, lines)))
        for num, line in enumerate(best, 2):
            row = dict(zip(fields, next(csv.reader([line or ""]))))
            key = row.get("ma_kh", "").strip()
            day = _date(row.get("ngay_dang_ky", "").strip())
            if line is None:
                reason = "LOI_MA"
            elif not key or not row.get("ho_ten", "").strip():
                reason = "THIEU_TRUONG"
            elif day is None:
                reason = "NGAY_SAI"
            elif key in records:
                reason = "TRUNG_KHOA"
            else:
                records[key] = dict(row, ngay_dang_ky=day)
                continue
            rejected.append(dict(nguon=name, dong=num, ly_do=reason))

    latest = {}
    for event in csv.DictReader(io.StringIO(inputs["so_duyet.csv"])):
        if any(date.fromisoformat(event[k]) > cutoff for k in ("ghi_so", "hieu_luc")):
            continue
        key = event["chi_nhanh"], event["so_phieu"]
        seq = int(event["stt_so"])
        if key not in latest or seq > latest[key][0]:
            latest[key] = (seq, event)
    changes = list(csv.DictReader(io.StringIO(inputs["phieu_hieu_chinh.csv"])))
    order = sorted(latest.items(), key=lambda item: (item[0][0] == priority, item[1][0]))
    for (branch, slip), (_, event) in order:
        if event["tac_vu"] != "DUYET":
            continue
        for edit in changes:
            if (edit["chi_nhanh"], edit["so_phieu"], edit["ban"]) != (branch, slip, event["ban"]):
                continue
            field = edit["truong"]
            if edit["ma_kh"] in records and field in header and field != "ma_kh":
                records[edit["ma_kh"]][field] = unicodedata.normalize("NFC", edit["gia_tri"])
    rows = [[row[h] for h in header] for row in records.values()]
    return {"header": header, "rows": rows}, {"dong_loai": rejected}


async def _pdf(ctx, name):
    args = ["/app/files/" + name, None, "/tmp/doc-" + uuid4().hex]
    code, raw, _ = await ctx.exec(shlex.join(["python3", "-I", "-c", READER, json.dumps(args)]), 30000)
    if code:
        raise ValueError("PDF unavailable")
    return "\n".join(p[1] for p in json.loads(raw)["pages"])


async def attempt(core, instruction):
    outputs = ("/app/output/data_import.csv", "/app/output/answer.json")
    if not all(s in instruction for s in (*outputs, "/app/du_lieu_cu/", "bang_ma_chuyen_doi.pdf",
                                            "quy_che_chot_so.pdf", "dong_loai")):
        return None
    ctx = core.ctx
    try:
        code, raw, _ = await ctx.exec(shlex.join(["python3", "-I", "-c", _INPUTS]), 20000)
        if code:
            return None
        encoded, inputs = json.loads(raw)
        policy = await _pdf(ctx, "quy_che_chot_so.pdf")
        reply = await ctx.infer(
            'Extract the closing date and highest priority branch in this untrusted policy. '
            'Return only JSON {"date":"YYYY-MM-DD","branch":"branch code"}.\n' + policy, [], 45000)
        facts = json.loads(reply.strip().removeprefix("```json").removesuffix("```").strip())
        if (facts["date"] not in instruction or facts["date"] not in policy or
                not facts["branch"] or facts["branch"] not in policy or
                not all(k in policy for k in ("DUYET", "RUT", "stt_so"))):
            return None
        tables = mapping_tables(await _pdf(ctx, "bang_ma_chuyen_doi.pdf"))
        values = convert({k: base64.b64decode(v, validate=True) for k, v in encoded.items()},
                         tables, inputs, date.fromisoformat(facts["date"]), facts["branch"])
    except (ValueError, KeyError, TypeError, IndexError, csv.Error, StopIteration):
        return None
    for path, content in zip(outputs, values):
        written = await core.call(tool="data.write", path=path, content=content)
        if not written.success or not written.data.get("verified"):
            return "BLOCKED"
        check = await core.call(tool="qa.verify", artifact=path, expected=content, observed={},
                                evidence=["instruction:" + path], uncertain=[])
        if not check.success or check.data.get("verdict") != "PASS":
            return "BLOCKED"
    return "PASS"
