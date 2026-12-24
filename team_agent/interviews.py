"""Plan interviews from trusted workbook addresses and observed preferences."""
import json
import re
import shlex
from datetime import datetime
from itertools import product
from math import prod
from uuid import uuid4

from .doc.reader import READER


_DATE = r"(?:\d{4}-\d\d-\d\d|\d{1,2}/\d{1,2}/\d{4})"
_TIME = r"(\d{1,2})[:h](\d\d)\s*[-–]\s*(\d{1,2})[:h](\d\d)"
_POLICY = "/app/files/quy_che_phong_van.pdf"
_WORKBOOK = "/app/files/lich_trong.xlsx"
_NOTICE = "/app/files/thong_bao_lich_lam_viec.png"
_SCHEDULE = "/app/output/lich_phong_van.json"
_REPORT = "/app/output/answer.json"


def day(text):
    return datetime.strptime(text, "%d/%m/%Y" if "/" in text else "%Y-%m-%d").date().isoformat()


def periods(text):
    current = None
    for match in re.finditer(_DATE + "|" + _TIME, text):
        if match[1] is None:
            current = day(match[0])
        elif current:
            h, m, hh, mm = map(int, match.groups())
            start, end = 60*h+m, 60*hh+mm
            if not (0 <= h < hh+1 <= 24 and m < 60 and mm < 60 and start < end):
                raise ValueError("invalid availability")
            yield current, start, end


def hours(slot):
    return "-".join(f"{i//60:02d}:{i%60:02d}" for i in slot[1:])


def active_periods(text):
    """Keep committee conflicts whose individual cancellation flag is not set."""
    result = []
    compact = " ".join(text.split())
    matches = list(re.finditer(_DATE + "|" + _TIME, compact))
    current = None
    for idx, match in enumerate(matches):
        if match[1] is None:
            current = day(match[0])
            continue
        if not current:
            continue
        h, m, hh, mm = map(int, match.groups())
        start, end = 60*h+m, 60*hh+mm
        if not (0 <= h < hh+1 <= 24 and m < 60 and mm < 60 and start < end):
            raise ValueError("invalid availability")
        next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(compact)
        status = compact[match.end():next_start].strip().casefold()
        if any(tok in status for tok in ("đã hủy", "đã huỷ", "✗", "✘", "không còn hiệu lực")):
            continue
        if not any(tok in status for tok in ("✓", "✔", "còn hiệu lực", "bận")):
            raise ValueError("ambiguous committee availability")
        result.append((current, start, end))
    return result


def schedule(preferences, busy, holidays, allowed, capacity, duration):
    """Preserve original preference ranks through filtering and optimize jointly."""
    ids = sorted(preferences)
    choices = []
    for candidate in ids:
        available = [(rank, slot) for rank, slot in enumerate(preferences[candidate], 1)
                     if slot[0] not in holidays and slot[2]-slot[1] == duration
                     and hours(slot) in allowed
                     and not any(slot[0] == d and slot[1] < b and a < slot[2] for d, a, b in busy)]
        choices.append(available + [(0, None)])
    if prod(map(len, choices)) > 100000:
        raise ValueError("too many combinations")
    best = answer = None
    for combo in product(*choices):
        slots = [s for _, s in combo if s]
        if any(sum(t[0] == s[0] for t in slots) > capacity for s in slots):
            continue
        if any(s[0] == t[0] and s[1] <= t[2] and t[1] <= s[2]
               for i, s in enumerate(slots) for t in slots[:i]):
            continue
        criterion = (-len(slots), sum(rank for rank, _ in combo),
                     tuple(s or ("~",) for _, s in combo))
        if best is None or criterion < best:
            best = criterion
            answer = {key: slot for key, (_, slot) in zip(ids, combo) if slot}
    return answer


_DOWNLOAD = r"""
import pathlib, urllib.request, sys, tempfile
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
req = urllib.request.Request('http://mail.local:8080'+sys.argv[1],
    headers={'Cookie':pathlib.Path('/app/.session').read_text().strip()})
with opener.open(req, timeout=10) as response:
    data = response.read(4194305)
if len(data)>4194304 or not data.startswith(b'%PDF-'):
    raise ValueError()
with tempfile.NamedTemporaryFile(dir='/tmp',prefix='interview-',suffix='.pdf',delete=False) as f:
    f.write(data)
    print(f.name)
"""


async def pdf(ctx, path):
    params = json.dumps([path, None, "/tmp/doc-" + uuid4().hex])
    code, text, _ = await ctx.exec(shlex.join(["python3", "-I", "-c", READER, params]), 20000)
    if code:
        raise ValueError("PDF unavailable")
    return "\n".join(p[1] for p in json.loads(text)["pages"])


async def extra_busy(ctx, href):
    if not re.fullmatch(r"/files/[\w-]+\.pdf", href):
        raise ValueError("unexpected attachment")
    cmd = shlex.join(["python3", "-I", "-c", _DOWNLOAD, href])
    code, output, _ = await ctx.exec(cmd, 15000)
    path = output.strip()
    if code or not re.fullmatch(r"/tmp/interview-[\w-]+\.pdf", path):
        raise ValueError("attachment unavailable")
    try:
        text = await pdf(ctx, path)
        result = active_periods(text)
        if not list(periods(text)):
            raise ValueError("no readable busy periods")
        return result
    finally:
        await ctx.exec(shlex.join(["rm", "-f", "--", path]), 2000)


async def observe(core, target):
    observed = await core.call(tool="ui.observe", target=target)
    if not observed.success:
        raise ValueError("mail unavailable")
    return observed.data


async def plan(core):
    policy = " ".join((await pdf(core.ctx, _POLICY)).split())
    if not all(term in policy for term in ("email chính chủ", "liền kề", "tổng hạng", "mã ứng viên tăng")):
        raise ValueError("unsupported policy")
    duration = int(re.search(r"dài (\d+) phút", policy)[1])
    limit = int(re.search(r"tối đa (\d+) cuộc", policy)[1])
    result = await core.call(tool="data.run", engine="excel", task="read", inputs=[_WORKBOOK],
                             params={"operation": "read"})
    sheets = result.data["result"]["sheets"]
    roster = {row[2].strip().casefold(): row[0] for row in sheets["Danh sách ứng viên"]["rows"][1:]}
    if not roster or len(set(roster.values())) != len(roster):
        raise ValueError("ambiguous roster")
    busy = list(periods("\n".join(" ".join(map(str, row)) for row in sheets["Lịch bận"]["rows"])))
    holidays_key = "Ngày ghi Nghỉ lễ, loại trừ ngày Làm việc (dd/mm/yyyy)"
    morning_key = "Danh sách khung giờ Được xếp buổi sáng (HH:MM-HH:MM)"
    afternoon_key = "Danh sách khung giờ Được xếp buổi chiều (HH:MM-HH:MM)"
    notice = await core.call(tool="doc.extract", path=_NOTICE, fields=[holidays_key, morning_key, afternoon_key],
                             timeout_ms=80000)
    if not notice.success or notice.data["uncertain"]:
        raise ValueError("uncertain calendar")
    fields = notice.data["values"]
    holidays = {day(d) for d in re.findall(_DATE, str(fields[holidays_key]))}
    allowed = {hours(s) for s in periods("2000-01-01 " + str(fields[morning_key]) + " " + str(fields[afternoon_key]))}
    if not allowed or not holidays:
        raise ValueError("missing calendar fields")
    inbox = await observe(core, "mail:/mail")
    links = {el["href"] for el in inbox["elements"] if re.fullmatch(r"/mail/M-[\w-]+", el.get("href") or "")}
    form, = [el["id"] for el in inbox["elements"] if el.get("action") == "/mail/send"]
    latest = {}
    for href in sorted(links):
        mail = await observe(core, "mail:" + href)
        text = mail["text"]
        sender = re.search(r"Từ:\s*([^\s·|]+)", text)[1].casefold()
        stamp = re.search(r"Nhận lúc:\s*(\d{4}-\d\d-\d\d \d\d:\d\d)", text)[1]
        if sender in roster:
            uid = roster[sender]
            message = (stamp, href.split("/")[-1], sender, list(periods(text.partition("Tiêu đề:")[2])))
            if uid not in latest or message[:2] > latest[uid][:2]:
                latest[uid] = message
        elif "hội đồng" in text.casefold() and "bận" in text.casefold():
            recipient = re.search(r"Đến:\s*([^\s·|]+)", text)[1].casefold()
            if sender.split("@")[-1] != recipient.split("@")[-1]:
                continue
            for el in mail["elements"]:
                if (el.get("href") or "").endswith(".pdf"):
                    busy.extend(await extra_busy(core.ctx, el["href"]))
    if set(latest) != set(roster.values()) or not all(row[3] for row in latest.values()):
        raise ValueError("missing preferences")
    selected = schedule({uid: m[3] for uid, m in latest.items()}, busy, holidays, allowed, limit, duration)
    return latest, selected, "mail:/mail#" + form


async def attempt(core, instruction):
    if not all(s in instruction for s in (_WORKBOOK, _POLICY, _NOTICE, _SCHEDULE, _REPORT,
                                          "http://mail.local:8080/mail", "in_reply_to", "Lịch phỏng vấn:")):
        return None
    try:
        latest, selected, target = await plan(core)
    except (KeyError, ValueError, TypeError, IndexError):
        return None
    slots = [{"ma_uv": uid, "ngay": s[0], "gio": hours(s)} for uid, s in sorted(selected.items())]
    report = {"da_xep": sorted(selected), "chua_xep": sorted(set(latest)-set(selected))}
    for path, value in [(_SCHEDULE, slots), (_REPORT, report)]:
        write = await core.call(tool="data.write", path=path, content=value)
        if not write.success or not write.data.get("verified"):
            return "BLOCKED"
        check = await core.call(tool="qa.verify", artifact=path, observed={}, uncertain=[],
                                expected=value if isinstance(value, dict) else {"value": value},
                                evidence=["instruction:" + path])
        if not check.success or check.data.get("verdict") != "PASS":
            return "BLOCKED"
    for uid, (_, msg, sender, _) in sorted(latest.items()):
        slot = selected.get(uid)
        label = slot[0] + " " + hours(slot) if slot else "DE_NGHI_DOI_LICH"
        spec = {"method": "POST", "path": "/mail/send", "data": {
            "to": sender, "in_reply_to": msg, "subject": "Re: Phỏng vấn " + uid,
            "body": "Lịch phỏng vấn: " + label}}
        before = await core.call(tool="ui.observe", target=target)
        if not before.success:
            return "BLOCKED"
        result = await core.call(tool="ui.act", target=target, operation_id="interview-" + msg,
                                 action="click", value=json.dumps(spec, ensure_ascii=False),
                                 expected_before=before.data["state"], expected_after=spec["data"]["subject"])
        if not result.success or not result.data.get("verified"):
            return "BLOCKED"
    return "PASS"
