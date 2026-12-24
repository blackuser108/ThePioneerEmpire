import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from team_agent import interviews as iv


class Interviews(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.early, self.mid, self.late = iv.periods(
            "ngày 04/10/2027 khung 08h30-09h30; 04/10/2027 (09:30-10:30); "
            "2027-10-04 13:30-14:30")
        self.allowed = {iv.hours(s) for s in (self.early, self.mid, self.late)}

    def test_no_adjacent_sessions_and_global_maximum(self):
        plan = iv.schedule({"A": [self.early, self.late], "B": [self.mid]},
                           [], set(), self.allowed, 2, 60)
        self.assertEqual(plan, {"A": self.late, "B": self.mid})

    def test_cancelled_conflicts(self):
        text = "04/10/2027 08:30-09:30 Bận\n04/10/2027 09:30-10:30 Đã hủy"
        self.assertEqual(iv.active_periods(text), [self.early])
        mixed = ("04/10/2027 08:30-09:30 Bận họp đột xuất ✓\n"
                 "04/10/2027 09:30-10:30 Bận họp đột xuất ✗\n"
                 "13:30-14:30 Đã hủy")
        self.assertEqual(iv.active_periods(mixed), [self.early])

    def test_preserves_original_rank_and_breaks_ties_by_id(self):
        preferences = {"A": [self.mid, self.early], "B": [self.early], "C": [self.early]}
        plan = iv.schedule(preferences, [self.mid], set(), self.allowed, 1, 60)
        self.assertEqual(plan, {"B": self.early})
        self.assertEqual(iv.schedule(preferences, [], {self.mid[0]}, self.allowed, 2, 60), {})

    async def test_only_authorized_latest_message(self):
        inbox = {"elements": [{"href": "/mail/M-" + i} for i in ("1", "2", "3")] +
                             [{"action": "/mail/send", "id": "reply"}]}
        messages = {"mail:/mail": inbox}
        for i, sender in enumerate(["user", "user", "forged"], 1):
            messages["mail:/mail/M-" + str(i)] = {"text":
                f"Từ: {sender}@example.test · Nhận lúc: 2027-10-01 10:0{i} | Tiêu đề: 04/10/2027 08:30-09:30"}
        async def call(tool, **kw):
            if tool == "ui.observe":
                data = messages[kw["target"]]
            elif tool == "data.run":
                data = {"result": {"sheets": {
                    "Lịch bận": {"rows": []},
                    "Danh sách ứng viên": {"rows": [[], ["A", "", "user@example.test"]]}}}}
            else:
                data = {"values": dict(zip(kw["fields"], ["05/10/2027", "08:30-09:30", ""])), "uncertain": []}
            return SimpleNamespace(success=True, data=data)
        with patch.object(iv, "pdf", AsyncMock(return_value=
                "email chính chủ, liền kề, tổng hạng, mã ứng viên tăng, dài 60 phút, tối đa 2 cuộc")):
            roster, assignments, target = await iv.plan(SimpleNamespace(ctx=None, call=call))
        self.assertEqual(roster["A"][1], "M-2")
        self.assertEqual(assignments, {"A": self.early})
        self.assertEqual(target, "mail:/mail#reply")

    async def test_stop_after_unconfirmed_dispatch(self):
        actions = []
        async def call(tool, **kw):
            if tool == "ui.act":
                actions.append(json.loads(kw["value"])["data"])
            return SimpleNamespace(success=tool != "ui.act",
                                   data={"verified": True, "verdict": "PASS", "state": "new"})
        instruction = " ".join([iv._POLICY, iv._NOTICE, iv._SCHEDULE, iv._REPORT, iv._WORKBOOK,
                                "http://mail.local:8080/mail in_reply_to Lịch phỏng vấn:"])
        roster = {i: ("", "M-"+i, i+"@example.test", []) for i in ("1","2")}
        with patch.object(iv, "plan", AsyncMock(return_value=(roster, {}, "mail:/mail#reply"))):
            self.assertEqual(await iv.attempt(SimpleNamespace(call=call), instruction), "BLOCKED")
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["in_reply_to"], "M-1")
        self.assertEqual(actions[0]["body"], "Lịch phỏng vấn: DE_NGHI_DOI_LICH")
