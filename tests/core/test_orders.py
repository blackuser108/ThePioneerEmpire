import unittest

from team_agent.orders import decide


class OrderTests(unittest.TestCase):
    base = ("Đơn hàng DH-11 | Khách hàng: synthetic (0900 111 222) | Trạng thái: Mới | "
            "Ngày đặt: 2026-02-18 | ITEM-BL-XL | Áo xanh cỡ XL | 200.000 ₫ | 2 |")
    phone = "số điện thoại 0900 111 222. "

    def test_sender_and_status_first(self):
        self.assertEqual(decide("số điện thoại 0900 111 223. Nhờ shop hủy đơn", self.base,
                                "2026-02-18"), "KHONG_XAC_MINH")
        self.assertEqual(decide(self.phone + "Nhờ shop hủy đơn", self.base.replace("Mới", "Đang giao"),
                                "2026-02-18"), "DANG_GIAO")

    def test_change_size(self):
        text = self.phone + "Đơn DH-11 mình đặt Áo xanh cỡ XL, nhờ shop đổi sang Áo xanh cỡ M giúp mình."
        action, fields, expected = decide(text, self.base, "2026-02-18")
        self.assertEqual((action, fields, expected),
                         ("doi-hang", {"sku": "ITEM-BL-XL", "new_sku": "ITEM-BL-M"}, "ITEM-BL-M"))
        self.assertEqual(decide(text, self.base, "2026-02-19"), "DANG_DONG_GOI")
        with self.assertRaises(ValueError):
            decide(text.replace("sang Áo", "sang Quần"), self.base, "2026-02-18")

    def test_change_address(self):
        text = self.phone + "Nhờ shop đổi địa chỉ giao của đơn DH-11 sang: 12 Đường A, phường B"
        self.assertEqual(decide(text + ". Cảm ơn.", self.base, "2026-02-19"), "THIEU_THONG_TIN")
        address = "12 Đường A, phường B, tỉnh C"
        self.assertEqual(decide(text + ", tỉnh C. Cảm ơn shop.", self.base, "2026-02-19"),
                         ("address", {"ship_address": address}, address))
