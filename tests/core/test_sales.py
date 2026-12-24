import contextlib
from datetime import date
import io
import json
import sys
from unittest import TestCase
from unittest.mock import patch

from team_agent.sales import _FETCH, _report, Question, questions, refund_month


class SalesTests(TestCase):
    def test_closing_day(self):
        delivery = date(2026, 12, 26)
        self.assertEqual(refund_month(delivery, date(2027, 1, 5), 5), "2026-12")
        self.assertEqual(refund_month(delivery, date(2027, 1, 6), 5), "2027-01")

    def test_report_queries(self):
        task = """http://shop.local:8080/admin Quy ước báo cáo doanh số không tạo, sửa, hủy hay xóa
1. (\x60q4\x60) Những khách hàng nào có tổng mua tháng 01/2027 vượt 10.000 đ?
2. (\x60q5\x60) Mặt hàng bán chạy nhất tháng 10/2026 qua kênh Website là mã hàng nào?"""
        self.assertEqual(questions(task), {"q4": Question("customers", "2027-01", limit=10000),
                                           "q5": Question("product", "2026-10", "website")})
        self.assertFalse(questions(task.replace("tổng mua", "tổng chiết khấu")))

    def test_paged_report(self):
        def table(header, *rows):
            return "<table>" + "".join("<tr><td>" + row.replace("|", "</td><td>") +
                                      "</td></tr>" for row in (header, *rows)) + "</table>"
        head = "Mã đơn|Mã khách|Hạng khách|Kênh|Trạng thái|Ngày giao"
        items = "SKU|Đơn giá|SL"
        pages = {
            "orders": table(head, "A|X|Sỉ|Website|Đã giao|2026-02-03",
                            "B|Z|Nội bộ|Website|Đã giao|2026-02-07",
                            "C|X|Sỉ|Website|Đã hủy|-") + '<a href="/admin/orders?page=2">2</a>',
            "orders?page=2": table(head, "D|Y|Lẻ|Website|Đã giao|2026-02-08",
                                    "E|X|Sỉ|Website|Đã giao|2026-01-11"),
            "orders/A": table(items, "P|1.000 ₫|2", "Gift|0 ₫|30"),
            "orders/B": table(items, "Q|3.000 ₫|2"),
            "orders/D": table(items, "W|2.000 ₫|1"),
            "refunds": table("Mã phiếu|Đơn|Số tiền|Tạo lúc", "1|A|100 ₫|2026-03-05T11:00:00",
                             "2|E|200 ₫|2026-02-06T10:03:00", "3|A|300 ₫|2026-03-06T00:01:00")
        }
        queries = {kind: Question(kind, "2026-02", limit=1700)
                   for kind in ("count", "product", "net", "customers")}
        out = io.StringIO()
        src = _FETCH.replace("base = ", "_web_get = fixture\nbase = ", 1)
        with patch.object(sys, "argv", ["", json.dumps([vars(q) for q in queries.values()])]), \
                contextlib.redirect_stdout(out):
            exec(src, {"fixture": lambda url: pages[url.split("/admin/")[1]]})
        self.assertEqual(_report(json.loads(out.getvalue()), queries, 5),
                         {"count": 3, "product": "Q", "net": 9700, "customers": ["Y"]})
