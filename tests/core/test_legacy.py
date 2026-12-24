"""Offline migration fixtures."""
import unittest
from datetime import date

from team_agent.legacy import attempt, convert, decode, mapping_tables


class LegacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_skip_unrelated_request(self):
        self.assertIsNone(await attempt(None, "Read files in /app/du_lieu_cu/"))

    def test_longest_match_controls_and_invalid_bytes(self):
        table = {b"a\xf9": "á", b"\xf9": "ự", b"\x01": "Ú"}
        self.assertEqual(decode(b"\x01 a\xf9 \xf9", table), "Ú á ự")
        self.assertIsNone(decode(b"\x80", table))
        with self.assertRaises(ValueError):
            mapping_tables("incomplete hex table")

    def test_order_rejects_dates_and_ledger(self):
        header = "ma_kh,ho_ten,don_vi,ngay_dang_ky,nhom\n"
        source = {
            "z.csv": (header + "1,A,H,2026-01-01,P\n2,B,H,31-12-2024,P\n").encode(),
            "a.csv": (header + "1,A,H,29/02/2025,P\n1,A,H,29/02/2024,P\n3,,H,01/01/2024,P\n").encode()
                     + b"4,\xff,H,01/01/2024,P\n",
        }
        inputs = {
            "mau_nhap.csv": header,
            "so_duyet.csv": (
                "stt_so,ghi_so,hieu_luc,chi_nhanh,so_phieu,ban,tac_vu\n"
                "11,2026-02-01,2026-02-01,B,1,2,DUYET\n"
                "9,2026-02-01,2026-02-01,B,1,1,DUYET\n"
                "12,2026-02-01,2026-02-02,B,1,,RUT\n"
                "1,2026-02-01,2026-02-01,HQ,1,1,DUYET\n"
                "2,2026-02-01,2026-02-01,B,2,1,DUYET\n"
                "13,2026-02-01,2026-02-01,B,2,,RUT\n"),
            "phieu_hieu_chinh.csv": (
                "chi_nhanh,so_phieu,ban,ma_kh,truong,gia_tri\n"
                "B,1,1,1,don_vi,stale\nB,1,2,1,nhom,B\nB,1,2,2,nhom,B\n"
                "HQ,1,1,1,nhom,HQ\nB,2,1,2,don_vi,revoked\n"),
        }
        output, report = convert(source, {"ascii": {}}, inputs, date(2026, 2, 1), "HQ")
        self.assertEqual(output["rows"], [["1", "A", "H", "2024-02-29", "HQ"],
                                          ["2", "B", "H", "2024-12-31", "B"]])
        self.assertEqual([(r["dong"], r["ly_do"]) for r in report["dong_loai"]],
                         [(2, "NGAY_SAI"), (4, "THIEU_TRUONG"), (5, "LOI_MA"), (2, "TRUNG_KHOA")])
