"""Regression tests for D2 harness fixes (XLSX subset QA, #fragment evidence, Xvfb drag/scroll/key, deadline write)."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from team_agent.contracts import Verify
from team_agent.data.validation import compare, subset_same
from team_agent.qa import handle as qa_handle
from team_agent.ui.driver import DRIVER_SOURCE


def _load_driver_ns():
    ns = {}
    exec(DRIVER_SOURCE, ns)
    return ns


class D2SubsetAndEvidenceTests(unittest.IsolatedAsyncioTestCase):
    def test_subset_same_xlsx_prefix_and_strict_types(self):
        expected = {
            "sheets": {
                "Sổ chi": [
                    ["Kỳ", "VPP"],
                    ["07/2026", 1818000],
                ]
            }
        }
        actual = {
            "sheets": {
                "Sổ chi": [
                    ["Kỳ", "VPP", "Ghi chú"],
                    ["07/2026", 1818000],
                    ["08/2026", 1227000],
                ],
                "Extra": [[1]],
            }
        }
        self.assertTrue(subset_same(expected, actual))
        # String vs int mismatch must fail
        bad_type = {"sheets": {"Sổ chi": [["Kỳ", "VPP"], ["07/2026", "1818000"]]}}
        self.assertFalse(subset_same(bad_type, actual))
        # Empty list/dict must not vacuously match non-empty
        self.assertFalse(subset_same({"sheets": {"Sổ chi": []}}, actual))
        self.assertFalse(subset_same({"sheets": {}}, actual))
        # compare() in subset vs exact
        v_sub = Verify(
            tool="qa.verify",
            artifact="/app/output/data.xlsx",
            expected=expected,
            observed=actual,
            evidence=["/app/files/data.xlsx"],
            uncertain=[],
            mode="subset",
        )
        self.assertEqual(compare(v_sub), ("PASS", []))
        v_exact = Verify(
            tool="qa.verify",
            artifact="/app/output/data.xlsx",
            expected=expected,
            observed=actual,
            evidence=["/app/files/data.xlsx"],
            uncertain=[],
            mode="exact",
        )
        self.assertEqual(compare(v_exact)[0], "REPAIR")

    async def test_qa_evidence_strips_page_fragment(self):
        from team_agent.contracts import Request

        class Ctx:
            sources = {"/app/files/rules.pdf"}
            copies = {}
            instruction = "Check rules"

            async def exec(self, cmd, timeout_ms):
                if cmd == "test -f '/app/files/rules.pdf'":
                    return 0, "", ""
                if "python3" in cmd:
                    return 0, json.dumps({"so_don_duyet": 1}), ""
                return 1, "", ""

        req = Request(
            version="2.1",
            call_id="c1",
            timeout_ms=5000,
            args={
                "tool": "qa.verify",
                "artifact": "/app/output/answer.json",
                "expected": {"so_don_duyet": 1},
                "observed": {},
                "evidence": ["/app/files/rules.pdf#p1"],
                "uncertain": [],
                "mode": "exact",
            },
        )
        res = await qa_handle(req, Ctx())
        self.assertEqual(res.data["verdict"], "PASS", res)

        # Output path with fragment must still be rejected
        req_bad = Request(
            version="2.1",
            call_id="c2",
            timeout_ms=5000,
            args={
                "tool": "qa.verify",
                "artifact": "/app/output/answer.json",
                "expected": {"so_don_duyet": 1},
                "observed": {},
                "evidence": ["/app/output/answer.json#p1"],
                "uncertain": [],
                "mode": "exact",
            },
        )
        res_bad = await qa_handle(req_bad, Ctx())
        self.assertEqual(res_bad.data["verdict"], "BLOCKED", res_bad)


class D2XvfbDriverTests(unittest.TestCase):
    def test_parse_drag_accepts_comma_and_arrow(self):
        ns = _load_driver_ns()
        parse_drag = ns["_parse_drag"]
        self.assertEqual(parse_drag("585,400,300,400"), (585, 400, 300, 400))
        self.assertEqual(parse_drag("10,20->30,40"), (10, 20, 30, 40))
        self.assertEqual(parse_drag("10,20:30,40"), (10, 20, 30, 40))
        self.assertEqual(parse_drag('{"x":1,"y":2,"to_x":3,"to_y":4}'), (1, 2, 3, 4))

    def test_xvfb_scroll_drag_and_key_mapping(self):
        ns = _load_driver_ns()
        recorded = []

        class Proc:
            returncode = 0
            stdout = "12345\n"
            stderr = ""

        def fake_run(argv, env, timeout):
            recorded.append(argv)
            return Proc()

        ns["_run_cmd"] = fake_run
        ns["_xvfb_window"] = lambda xdotool, env, timeout: ("12345", "TestWin")
        with patch.object(ns["shutil"], "which", return_value="/usr/bin/xdotool"):
            # scroll with x,y,-5 -> mousemove then click --repeat 5 --delay 30 4
            recorded.clear()
            out = ns["_handle_xvfb"]({"op": "act", "action": "scroll", "value": "770,400,-5"}, 5.0)
            self.assertTrue(out.get("ok"), out)
            self.assertEqual(recorded[0], ["/usr/bin/xdotool", "mousemove", "--sync", "770", "400"])
            self.assertEqual(recorded[1], ["/usr/bin/xdotool", "click", "--repeat", "5", "--delay", "30", "4"])

            # scroll down with x,y,5 -> button 5
            recorded.clear()
            out = ns["_handle_xvfb"]({"op": "act", "action": "scroll", "value": "200,150,5"}, 5.0)
            self.assertTrue(out.get("ok"), out)
            self.assertEqual(recorded[1], ["/usr/bin/xdotool", "click", "--repeat", "5", "--delay", "30", "5"])

            # drag comma-separated
            recorded.clear()
            out = ns["_handle_xvfb"]({"op": "act", "action": "drag", "value": "585,400,300,400"}, 5.0)
            self.assertTrue(out.get("ok"), out)
            self.assertIn("mousedown", recorded[0])
            self.assertIn("mouseup", recorded[0])

            # key mapping ctrl+- -> ctrl+minus, enter -> Return, alt+left -> alt+Left
            for raw_key, want in [("ctrl+-", "ctrl+minus"), ("enter", "Return"), ("alt+left", "alt+Left"), ("pagedown", "Page_Down")]:
                recorded.clear()
                out = ns["_handle_xvfb"]({"op": "act", "action": "key", "value": raw_key}, 5.0)
                self.assertTrue(out.get("ok"), out)
                self.assertEqual(recorded[0], ["/usr/bin/xdotool", "key", "--", want])


if __name__ == "__main__":
    unittest.main()
