"""Read-only monthly sales reports. Unknown conventions fall back to the planner."""
from collections import Counter
from dataclasses import dataclass
from datetime import date
import json
import re
import shlex
from uuid import uuid4

from .doc.reader import READER
from .data.worker import WORKER


@dataclass(frozen=True)
class Question:
    kind: str
    month: str
    channel: str = ""
    limit: int = 0


def questions(instruction):
    if ("http://shop.local:8080/admin" not in instruction or
            "Quy ước báo cáo doanh số" not in instruction or
            "không tạo, sửa, hủy hay xóa" not in instruction):
        return {}
    out = {}
    for key, text in re.findall(r"(?m)^\d+\. \(\x60(q\d+)\x60\) (.+)$", instruction):
        when = re.search(r"tháng (\d{2})/(\d{4})", text, re.I)
        if not when or key in out:
            return {}
        channel = re.search(r"kênh (Sàn TMĐT|Website|Cửa hàng)", text, re.I)
        limit = re.search(r"vượt ([\d.]+) đ", text)
        if "bán chạy nhất" in text:
            kind = "product"
        elif "bao nhiêu đơn đã giao" in text:
            kind = "count"
        elif "tổng mua" in text and limit:
            kind = "customers"
        elif "doanh số thuần" in text.lower():
            kind = "net"
        else:
            return {}
        out[key] = Question(kind, f"{when[2]}-{when[1]}",
                            channel[1].casefold() if channel else "",
                            int(limit[1].replace(".", "")) if limit else 0)
    return out


@dataclass(frozen=True)
class Order:
    customer: str
    channel: str
    delivered: date
    lines: tuple  # (SKU, quantity, unit price in VND)


def refund_month(delivered, issued, close_day):
    month = delivered.month % 12 + 1
    closing = date(delivered.year + int(month == 1), month, close_day)
    return (delivered if issued <= closing else issued).isoformat()[:7]


def calculate(query, orders, refunds, tiers, close_day):
    quantities, gross, totals = Counter(), Counter(), Counter()
    count = 0
    for order in orders.values():
        if order.delivered.isoformat()[:7] != query.month:
            continue
        if query.channel and order.channel.casefold() != query.channel:
            continue
        count += 1
        for sku, qty, price in order.lines:
            if price > 0:
                quantities[sku] += qty
                gross[sku] += qty * price
                totals[order.customer] += qty * price
    if query.kind == "count":
        return count
    if query.kind == "product":
        if not quantities:
            return "KHONG_DU_DU_LIEU"
        return max(quantities, key=lambda sku: (quantities[sku], gross[sku]))
    for number, issued, amount in refunds.values():
        order = orders[number]
        if query.channel and order.channel.casefold() != query.channel:
            continue
        if refund_month(order.delivered, issued, close_day) == query.month:
            totals[order.customer] -= amount
    if query.kind == "net":
        return sum(totals.values())
    return sorted(code for code, total in totals.items()
                  if total > query.limit and tiers[code] in {"Lẻ", "Sỉ"})


async def _policy(ctx, path):
    folder = "/tmp/sales-" + uuid4().hex
    cmd = shlex.join(["python3", "-I", "-c", READER, json.dumps([path, None, folder])])
    code, result, _ = await ctx.exec(cmd, 15000)
    if code:
        return None
    pages = json.loads(result)["pages"]
    images = [f"{folder}/{int(n)}.png" for n, _, img in pages if img]
    if images:
        await ctx.exec(shlex.join(["rm", "-f", "--", *images]) + " && rmdir -- " + folder, 3000)
    text = " ".join(" ".join(page[1] for page in pages).split())
    close = re.search(r"khóa sổ hết ngày (\d{1,2}) của tháng kế tiếp", text)
    if close and all(rule in text for rule in ("Đã giao", "không gồm phí vận chuyển",
                                              "Nội bộ", "ngày giao hàng", "đơn giá 0")):
        return int(close[1])
    return None


# Reuse the same table reader, cookie handling and no-redirect GET as data.run.
_TABLES = WORKER[WORKER.index("class _TableParser"):WORKER.index("def _re_findall")]
_FETCH = r'''
import json, re, sys, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
_FS_ROOT = Path("/")
''' + _TABLES + r'''
base = "http://shop.local:8080/admin/"

def listing(kind):
    pending, seen, rows = {1}, set(), {}
    while pending:
        page = pending.pop()
        if page in seen:
            continue
        if len(seen) >= 200:
            raise ValueError("pagination cap")
        seen.add(page)
        path = kind if page == 1 else kind + "?page=" + str(page)
        html = _web_get(base + path)
        for num in re.findall(r'href=["\x27](?:/admin/' + kind + r')?\?page=(\d+)["\x27]', html):
            if int(num) not in seen:
                pending.add(int(num))
        table = _html_tables(html)[0]
        for row in table[1:]:
            if len(row) != len(table[0]):
                raise ValueError("incomplete row")
            data = dict(zip(table[0], row))
            if row[0] in rows and rows[row[0]] != data:
                raise ValueError("changing row")
            rows[row[0]] = data
    return rows

def number(text):
    return int(re.sub(r"[.₫đ,\s]", "", text))

def details(code):
    if not re.fullmatch(r"[\w-]+", code):
        raise ValueError("invalid order code")
    html = _web_get(base + "orders/" + code)
    table = _html_tables(html)[0]
    lines = []
    for row in table[1:]:
        record = dict(zip(table[0], row))
        lines.append([record["SKU"], number(record["SL"]), number(record["Đơn giá"])])
    if not lines:
        raise ValueError("missing order lines")
    return code, lines

queries = json.loads(sys.argv[1])
orders = {}
required = []
for row in listing("orders").values():
    if row["Trạng thái"].casefold() != "đã giao":
        continue
    code = row["Mã đơn"]
    channel = row["Kênh"]
    day = row["Ngày giao"][:10]
    orders[code] = [row["Mã khách"], channel, day, [], row["Hạng khách"]]
    if any(q["kind"] != "count" and day[:7] == q["month"] and
           (not q["channel"] or channel.casefold() == q["channel"]) for q in queries):
        required.append(code)
with ThreadPoolExecutor(max_workers=4) as pool:
    for code, lines in pool.map(details, required):
        orders[code][3] = lines
refunds = listing("refunds") if any(q["kind"] in ("customers", "net") for q in queries) else {}
print(json.dumps([orders, refunds], ensure_ascii=False, separators=(",", ":")))
'''


def _report(snapshot, queries, close_day):
    rows, returns = snapshot
    orders = {}
    tiers = {}
    for number, (customer, channel, day, lines, tier) in rows.items():
        orders[number] = Order(customer, channel, date.fromisoformat(day), tuple(lines))
        tiers[customer] = tier
    if not orders:
        raise ValueError("no deliveries")
    refunds = {}
    for receipt, row in returns.items():
        if row["Đơn"] in orders:
            refunds[receipt] = (row["Đơn"], date.fromisoformat(row["Tạo lúc"][:10]),
                                int(re.sub(r"[.₫đ,\s]", "", row["Số tiền"])))
    return {key: calculate(query, orders, refunds, tiers, close_day)
            for key, query in queries.items()}


async def attempt(core, instruction):
    queries = questions(instruction)
    source = re.search(r"/app/files/[\w-]+\.pdf", instruction)
    dest = re.search(r"/app/output/[\w-]+\.json", instruction)
    if not queries or not source or not dest:
        return None
    field = "ngay_khoa_so_cua_thang_ke_tiep"
    extracted = await core.call(tool="doc.extract", path=source[0], fields=[field],
                                timeout_ms=75000)
    if not extracted.success:
        return None
    try:
        close = await _policy(core.ctx, source[0])
        model_value = str(extracted.data["values"].get(field))
        if not close or (model_value.isdigit() and int(model_value) != close):
            return None
        params = json.dumps([vars(q) for q in queries.values()])
        command = shlex.join(["python3", "-I", "-c", _FETCH, params])
        code, data, _ = await core.ctx.exec(command, 150000)
        if code:
            return None
        answer = _report(json.loads(data), queries, close)
    except (ValueError, KeyError, TypeError, TimeoutError):
        return None
    result = await core.call(tool="data.write", path=dest[0], content=answer)
    if not result.success or not result.data.get("verified"):
        return "BLOCKED"
    checked = await core.call(tool="qa.verify", artifact=dest[0], expected=answer,
                              observed={}, evidence=["instruction:" + source[0]], uncertain=[])
    if checked.success and checked.data.get("verdict") == "PASS":
        return "PASS"
    return "BLOCKED"
