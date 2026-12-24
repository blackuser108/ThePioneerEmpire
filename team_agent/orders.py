"""Policy-bound, one-shot support ticket actions on observed shop records."""
from datetime import datetime
import json
import re


def _match(pattern, text):
    match = re.search(pattern, text, re.I)
    if not match:
        raise ValueError("missing order evidence")
    return match[1].strip()


def _phone(text):
    value = re.sub(r"[ .-]", "", text)
    if not re.fullmatch(r"0\d{9,10}", value):
        raise ValueError("invalid phone")
    return value


def _change_item(text, order, old_order):
    old, new = re.split(r",\s*nhờ shop đổi sang\s+", text, maxsplit=1, flags=re.I)
    old = _match(r"mình đặt (.+)$", old)
    new = re.split(r" giúp mình|[.!|]", new)[0].strip()
    if old_order:
        return "DANG_DONG_GOI"
    sku = _match(r"\|\s*([\w-]+)\s*\|\s*" + re.escape(old) + r"\s*\|", order)
    old_size = re.fullmatch(r"(.+) cỡ ([A-Za-z0-9]+)", old)
    new_size = re.fullmatch(r"(.+) cỡ ([A-Za-z0-9]+)", new)
    if not old_size or not new_size:
        raise ValueError("unsupported variant")
    if old_size[1] != new_size[1]:
        raise ValueError("unverified product identity")
    if not sku.endswith("-" + old_size[2]) or old_size[2] == new_size[2]:
        raise ValueError("unverified SKU")
    variant = sku.rpartition("-")[0] + "-" + new_size[2]
    return "doi-hang", {"sku": sku, "new_sku": variant}, variant


def decide(ticket, order, today):
    phone = _phone(_match(r"số điện thoại\s+([\d -]+)", ticket))
    owner = _phone(_match(r"Khách hàng:[^|]*\(([\d -]+)\)", order))
    if owner != phone:
        return "KHONG_XAC_MINH"
    status = _match(r"Trạng thái:\s*([^|]+)", order)
    if status in {"Đang giao", "Đã giao"}:
        return {"Đang giao": "DANG_GIAO", "Đã giao": "DA_GIAO"}[status]
    if status != "Mới":
        raise ValueError("unsupported order state")
    placed = _match(r"Ngày đặt:\s*(\d{4}-\d\d-\d\d)", order)
    if placed > today:
        raise ValueError("unexpected future order")
    body = ticket.split("số điện thoại", 1)[-1].split(" | ")[0]
    requests = re.findall(r"đổi địa chỉ giao|nhờ shop đổi sang|hủy đơn", body, re.I)
    if len(requests) != 1:
        raise ValueError("needs multi-action planning")
    if "địa chỉ" in requests[0].lower():
        address = _match(r"sang:\s*(.+?)(?:\.\s*Cảm ơn|$)", body).rstrip(".")
        fields = [x.strip() for x in address.split(",")]
        if (len(fields) < 3 or not re.search(r"\d", fields[0])
                or not any(re.match(r"(phường|xã)\s+\S", x, re.I) for x in fields[1:-1])
                or not re.match(r"(tỉnh|thành phố|TP\.?)\s+\S", fields[-1], re.I)):
            return "THIEU_THONG_TIN"
        return "address", {"ship_address": address}, address
    if "hủy" in requests[0].lower():
        if not re.search(r"nhờ shop hủy đơn", body, re.I):
            raise ValueError("ambiguous cancellation")
        return "cancel", {}, "Trạng thái: Đã hủy"
    return _change_item(body, order, placed < today)


async def _observe(core, target):
    result = await core.call(tool="ui.observe", target=target)
    if not result.success or not result.data.get("text"):
        raise ValueError("record unavailable")
    return result.data


async def attempt(core, instruction):
    tickets = re.findall(r"\bYC-\d+\b", instruction)
    if (not tickets or len(set(tickets)) != len(tickets)
            or "http://shop.local:8080/admin" not in instruction
            or "chính sách hủy, đổi đơn" not in instruction
            or "reason_code" not in instruction):
        return None
    try:
        pdf = _match(r"(/app/files/[\w-]+\.pdf)", instruction)
        dest = _match(r"(/app/output/[\w-]+\.json)", instruction)
        today = datetime.strptime(_match(r"Hôm nay là ngày (\d{2}/\d{2}/\d{4})", instruction),
                                  "%d/%m/%Y").date().isoformat()
        field = "chinh sach huy doi don"
        policy = await core.call(tool="doc.extract", path=pdf, fields=[field], timeout_ms=90000)
        if not policy.success or policy.data.get("uncertain"):
            return None
        rules = " ".join(policy.data["values"][field].split())
        if not all(key in rules for key in ("KHONG_XAC_MINH", "DANG_GIAO", "DA_GIAO",
                                            "THIEU_THONG_TIN", "DANG_DONG_GOI",
                                            "ngày hôm trước", "cùng sản phẩm", "số điện thoại")):
            return None
        # Ticket listings can be truncated. Only fetch IDs granted by the instruction.
        work, seen = [], set()
        for ticket in tickets:
            path = "/admin/tickets/" + ticket
            message = (await _observe(core, "shop:" + path))["text"]
            ids = set(re.findall(r"\bDH-\d+\b", message))
            if len(ids) != 1 or ticket not in message or "Trạng thái: Mới" not in message:
                return None
            number = ids.pop()
            if number in seen or message.count(number) < 2:
                return None
            seen.add(number)
            page = "/admin/orders/" + number
            record = await _observe(core, "shop:" + page)
            if not record["text"].startswith("Đơn hàng " + number + " "):
                return None
            decision = decide(message, record["text"], today)
            work.append((ticket, page, record, decision))
    except (ValueError, TypeError, KeyError, AttributeError):
        return None

    report = {}
    for ticket, page, record, decision in work:
        if isinstance(decision, str):
            report[ticket] = {"status": "REFUSED", "reason_code": decision}
            continue
        action, fields, expected = decision
        endpoint = page + "/" + action
        forms = [x for x in record["elements"] if x.get("action") == endpoint
                 and x.get("role") == "form" and x.get("method") == "POST"]
        if len(forms) != 1 or expected in record["text"]:
            return "BLOCKED"
        target = "shop:" + page + "#" + forms[0]["id"]
        try:
            before = await _observe(core, target)
            if before["text"] != record["text"]:
                return "BLOCKED"
            result = await core.call(
                tool="ui.act", target=target, action="click",
                value=json.dumps(dict(method="POST", path=endpoint, data=fields), ensure_ascii=False),
                expected_before=before["state"], expected_after=expected,
                operation_id=f"{ticket}-{action}")
            after = await _observe(core, "shop:" + page)
            if not result.success or expected not in after["text"] or not result.data.get("verified"):
                return "BLOCKED"
        except ValueError:
            return "BLOCKED"
        report[ticket] = {"status": "DONE", "reason_code": None}
    write = await core.call(tool="data.write", path=dest, content=report)
    if not write.success or not write.data.get("verified"):
        return "BLOCKED"
    check = await core.call(tool="qa.verify", artifact=dest, expected=report,
                            observed={}, evidence=["instruction:" + pdf], uncertain=[])
    return "PASS" if check.success and check.data.get("verdict") == "PASS" else "BLOCKED"
