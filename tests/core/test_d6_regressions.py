"""Regression tests for Domain 6 (channel-level UI QA completion, 1-turn GUI enter/clicks, GUI wait)."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from team_agent.core.hybrid import RunState, TaskProfile
from team_agent.ui.driver import DRIVER_SOURCE


def _load_driver():
    ns = {}
    exec(DRIVER_SOURCE, ns)
    return ns


class D6RegressionTests(unittest.TestCase):
    def test_multi_url_shop_mutations_complete_after_one_verified_shop_target(self):
        prof = TaskProfile.parse(
            "Xử lý YC-1671..YC-1693 tại http://shop.local:8080/erp, áp mã giảm giá và ghi /app/output/answer.json"
        )
        st = RunState(prof)
        ok = SimpleNamespace(success=True, data={"verified": True})
        for u in ("shop:/erp?m=ban-hang&id=DH-1", "shop:/erp?m=ban-hang&id=DH-2", "shop:/erp?m=ho-tro&id=YC-1"):
            st.record("ui.observe", {"target": u}, SimpleNamespace(success=True, data={}))
            st.record("ui.act", {"target": u, "action": "click"}, ok)
        st.record("data.write", {"path": "/app/output/answer.json", "content": {"ok": 1}}, ok)
        st.record("qa.verify", {"artifact": "/app/output/answer.json", "mode": "exact"},
                  SimpleNamespace(success=True, data={"verdict": "PASS"}))
        # Not complete until at least one ui:shop: target is verified
        self.assertFalse(st.complete())
        st.record("qa.verify", {"artifact": "ui:shop:/erp?m=ban-hang&id=DH-1", "mode": "subset"},
                  SimpleNamespace(success=True, data={"verdict": "PASS"}))
        self.assertEqual(st.unverified(), set())
        self.assertTrue(st.complete())

    def test_gui_local_type_with_enter_and_chained_clicks(self):
        ns = _load_driver()
        sent = []

        def fake_http(url, method="GET", headers=None, body=None, timeout=10.0):
            sent.append(json.loads(body.decode("utf-8")))
            return 200, "application/json", b'{"ok":true}'

        ns["_http_req"] = fake_http
        with tempfile.TemporaryDirectory() as td:
            tok = Path(td) / "tok"
            tok.write_text("secret-tok", encoding="utf-8")
            with patch.dict(os.environ, {"TEAM_GUI_BASE_URL": "http://127.0.0.1:9999", "TEAM_GUI_TOKEN_FILE": str(tok)}):
                res1 = ns["_handle_gui_local"]({
                    "op": "act", "channel": "gui.local", "allowed_hosts": ["127.0.0.1"],
                    "action": "type",
                    "value": json.dumps({"fields": [{"x": 360, "y": 62, "text": "erp.local:8080/erp?m=nghi-phep&id=NP-6170"}], "enter": True}),
                }, 5.0)
                self.assertTrue(res1.get("ok"), res1)
                self.assertEqual([s["type"] for s in sent], ["click", "key", "key", "type", "key"])
                self.assertEqual(sent[-1]["keys"], ["return"])

                sent.clear()
                res2 = ns["_handle_gui_local"]({
                    "op": "act", "channel": "gui.local", "allowed_hosts": ["127.0.0.1"],
                    "action": "click",
                    "value": json.dumps({"clicks": [[415, 278], [400, 329]]}),
                }, 5.0)
                self.assertTrue(res2.get("ok"), res2)
                self.assertEqual(sent, [{"type": "click", "x": 415, "y": 278}, {"type": "click", "x": 400, "y": 329}])


    def test_data_run_ignores_python312_syntax_warning_in_regex_string(self):
        import asyncio
        import subprocess
        from team_agent.contracts import Request
        from team_agent.data import handle as data_handle

        class MergedCtx:
            async def exec(self, command, timeout_ms):
                cp = subprocess.run(command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                return cp.returncode, cp.stdout, ""

        req = Request(
            version="2.1", call_id="c-warn", timeout_ms=10000,
            args={
                "tool": "data.run", "engine": "python", "task": "regex",
                "inputs": [],
                "params": {
                    "operation": "transform",
                    "code": "t = re_sub('\\s+', ' ', 'a   b\t c')\nresult = t",
                },
            },
        )
        res = asyncio.run(data_handle(req, MergedCtx()))
        self.assertTrue(res.success, res.error)
        self.assertEqual(res.data["result"]["value"], "a b c")

    def test_ui_act_normalizes_triple_click_and_hotkey_aliases(self):
        from team_agent.agent import _tool_arguments

        a1 = _tool_arguments("ui.act", json.dumps({
            "target": "gui.local:desktop", "action": "triple_click", "value": "100,200",
            "expected_before": "s1", "expected_after": "screen_changed", "operation_id": "op1",
        }))
        self.assertEqual(a1["action"], "double_click")
        a2 = _tool_arguments("ui.act", json.dumps({
            "target": "gui.local:desktop", "action": "hotkey", "value": "ctrl+w",
            "expected_before": "s1", "expected_after": "screen_changed", "operation_id": "op2",
        }))
        self.assertEqual(a2["action"], "key")

    def test_qa_instruction_clause_match_and_excludes_output_from_hints(self):
        import asyncio
        from team_agent.contracts import Request
        from team_agent.qa import handle as qa_handle

        class Ctx:
            sources = {"/app/output/answer.json"}
            copies = {}
            instruction = "Với mỗi đơn: duyệt, hoặc từ chối kèm đúng mã lý do theo quy chế."

            async def exec(self, cmd, timeout_ms):
                return 0, json.dumps({"da_duyet": ["DH-1"], "tu_choi": {}}), ""

        # Semicolon-appended note after a >=20 char exact instruction clause passes
        req_ok = Request(
            version="2.1", call_id="c-q1", timeout_ms=5000,
            args={"tool": "qa.verify", "artifact": "/app/output/answer.json",
                  "expected": {"da_duyet": ["DH-1"], "tu_choi": {}}, "observed": {},
                  "evidence": ["instruction: duyệt, hoặc từ chối kèm đúng mã lý do theo quy chế; xếp theo giờ"],
                  "uncertain": []},
        )
        res_ok = asyncio.run(qa_handle(req_ok, Ctx()))
        self.assertEqual(res_ok.data["verdict"], "PASS", res_ok)

        # Pure forged excerpt still blocks and must NOT suggest /app/output/answer.json
        req_bad = Request(
            version="2.1", call_id="c-q2", timeout_ms=5000,
            args={"tool": "qa.verify", "artifact": "/app/output/answer.json",
                  "expected": {"da_duyet": ["DH-1"], "tu_choi": {}}, "observed": {},
                  "evidence": ["instruction:completely forged text"],
                  "uncertain": []},
        )
        res_bad = asyncio.run(qa_handle(req_bad, Ctx()))
        self.assertEqual(res_bad.data["verdict"], "BLOCKED", res_bad)
        self.assertNotIn("/app/output/answer.json", " ".join(res_bad.data["issues"]))

    def test_gui_local_guard_blocks_web_get_in_data_run(self):
        prof = TaskProfile.parse("Mở Chromium tại http://gui.local:8000 và ghi /app/output/answer.json")
        with self.assertRaises(ValueError):
            prof.guard("data.run", {"engine": "python", "params": {"code": "result = web_get('http://erp.local:8080/')"}})

class D6MacroGuardAndClosingNudgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_gui_local_macro_blocks_taskbar_and_tabbar_and_nudge_includes_last_ui_state(self):
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = "Mở Chromium tại http://gui.local:8000 để xử lý đơn và ghi `/app/output/answer.json`."
        def resp(rid, calls=None, content=None):
            return SimpleNamespace(
                id=rid, model="fake-model", usage=SimpleNamespace(total_tokens=10),
                choices=[SimpleNamespace(
                    finish_reason="tool_calls" if calls else "stop",
                    message=SimpleNamespace(content=content, tool_calls=list(calls or [])),
                )],
            )
        def mkc(cid, name, args):
            return SimpleNamespace(id=cid, type="function", function=SimpleNamespace(name=name, arguments=json.dumps(args)))

        responses = [
            resp("r1", calls=[mkc("c1", "ui_observe", {"target": "gui.local:desktop"})]),
            # Macro type field on taskbar y=705 -> MUST be blocked
            resp("r2", calls=[mkc("c2", "ui_act", {
                "target": "gui.local:desktop", "action": "type",
                "value": json.dumps({"fields": [{"x": 280, "y": 705, "text": "HET_PHEP"}]}),
                "expected_before": "gui.local|screen:s1", "expected_after": "screen_changed", "operation_id": "op1",
            })]),
            # Macro key click on taskbar y=690 -> MUST be blocked
            resp("r3", calls=[mkc("c3", "ui_act", {
                "target": "gui.local:desktop", "action": "key",
                "value": json.dumps({"click": [120, 690], "sequence": ["home", "down", "return"]}),
                "expected_before": "gui.local|screen:s1", "expected_after": "screen_changed", "operation_id": "op2",
            })]),
            # Macro clicks on tabbar close zone x=500,y=22 -> MUST be blocked
            resp("r4", calls=[mkc("c4", "ui_act", {
                "target": "gui.local:desktop", "action": "click",
                "value": json.dumps({"clicks": [[500, 22]]}),
                "expected_before": "gui.local|screen:s1", "expected_after": "screen_changed", "operation_id": "op3",
            })]),
            # Valid mutation -> updates last_ui_state to gui.local|screen:s2
            resp("r5", calls=[mkc("c5", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": "300,400",
                "expected_before": "gui.local|screen:s1", "expected_after": "screen_changed", "operation_id": "op4",
            })]),
            # Attempt to finish without ui qa_verify -> nudge must include exact gui.local|screen:s2
            resp("r6", content="done early"),
            resp("r7", content="stop"),
        ]
        seen_msgs = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                seen_msgs.append(kwargs["messages"])
                return responses.pop(0) if responses else resp("r-end", content="stop")
        class FakeEnv:
            async def exec(self, command, timeout_sec):
                return 0, "", ""
        async def fake_ui(req, ctx):
            if req.args.tool == "ui.act":
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "screen_changed", "page_state": "gui.local|screen:s2",
                                    "operation_id": req.args.operation_id, "verified": True},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "gui.local|screen:s1", "page_state": "gui.local|screen:s1", "elements": []},
                          evidence=["ok"], error=None)

        with tempfile.TemporaryDirectory() as td:
            gw = FakeGW()
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: gw
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(
                adapter, {"ui": fake_ui}, trajectory=trajectory
            )
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), SimpleNamespace())
            evs = json.loads((Path(td) / "trajectory.json").read_text(encoding="utf-8"))["events"]
            tool_errs = [e["result"]["error"]["message"] for e in evs if e.get("type") == "tool" and not e["result"]["success"]]
            self.assertEqual(sum("OS taskbar" in m for m in tool_errs), 2, tool_errs)
            self.assertEqual(sum("tab bar close-button zone" in m for m in tool_errs), 1, tool_errs)
            nudge_texts = [m["content"] for msgs in seen_msgs for m in msgs if m.get("role") == "user" and "Task is not complete yet" in str(m.get("content", ""))]
            self.assertTrue(any("gui.local|screen:s2" in t and "do NOT call redundant ui_observe" in t for t in nudge_texts), nudge_texts)

    async def test_gui_local_blocks_same_y_horizontal_scrub_loop(self):
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = "Mở Chromium tại http://gui.local:8000 để xử lý đơn và ghi `/app/output/answer.json`."
        def resp(rid, calls=None, content=None):
            return SimpleNamespace(
                id=rid, model="fake-model", usage=SimpleNamespace(total_tokens=10),
                choices=[SimpleNamespace(
                    finish_reason="tool_calls" if calls else "stop",
                    message=SimpleNamespace(content=content, tool_calls=list(calls or [])),
                )],
            )
        def mkc(cid, name, args):
            return SimpleNamespace(id=cid, type="function", function=SimpleNamespace(name=name, arguments=json.dumps(args)))

        responses = [
            resp("r1", calls=[mkc("c1", "ui_observe", {"target": "gui.local:desktop"})]),
            resp("r2", calls=[mkc("c2", "ui_act", {"target": "gui.local:desktop", "action": "click", "value": "320,273", "expected_before": "gui.local|screen:s1", "expected_after": "screen_changed", "operation_id": "op1"})]),
            resp("r3", calls=[mkc("c3", "ui_act", {"target": "gui.local:desktop", "action": "click", "value": "350,273", "expected_before": "gui.local|screen:s2", "expected_after": "screen_changed", "operation_id": "op2"})]),
            resp("r4", calls=[mkc("c4", "ui_act", {"target": "gui.local:desktop", "action": "click", "value": "290,273", "expected_before": "gui.local|screen:s3", "expected_after": "screen_changed", "operation_id": "op3"})]),
            resp("r5", calls=[mkc("c5", "ui_act", {"target": "gui.local:desktop", "action": "click", "value": "370,274", "expected_before": "gui.local|screen:s4", "expected_after": "screen_changed", "operation_id": "op4"})]),
            resp("r6", content="stop"),
        ]
        n_state = [1]
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                return responses.pop(0) if responses else resp("r-end", content="stop")
        class FakeEnv:
            async def exec(self, command, timeout_sec):
                return 0, "", ""
        async def fake_ui(req, ctx):
            if req.args.tool == "ui.act":
                n_state[0] += 1
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "screen_changed", "page_state": f"gui.local|screen:s{n_state[0]}",
                                    "operation_id": req.args.operation_id, "verified": True},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "gui.local|screen:s1", "page_state": "gui.local|screen:s1", "elements": []},
                          evidence=["ok"], error=None)

        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(adapter, {"ui": fake_ui}, trajectory=trajectory)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), SimpleNamespace())
            evs = json.loads((Path(td) / "trajectory.json").read_text(encoding="utf-8"))["events"]
            tool_errs = [e["result"]["error"]["message"] for e in evs if e.get("type") == "tool" and not e["result"]["success"]]
            self.assertTrue(any("SAME-Y CLICK LOOP" in m for m in tool_errs), tool_errs)

    def test_screen_geometry_reports_wide_colored_buttons_as_buttons_even_with_many_inputs(self):
        from team_agent.core.screen import GEOMETRY_SCRIPT, geometry_hint

        ns = {}
        exec(GEOMETRY_SCRIPT, ns)
        w, h = 1280, 720
        rgb = bytearray(b"\xff" * (3 * w * h))
        def line(x, y, width, color):
            i = 3 * (w * y + x)
            rgb[i:i + width * 3] = bytes(color) * width
        # Add 14 grey bordered input boxes above y=180 to exceed boxes[:12]
        for idx in range(14):
            bx = 40 + (idx % 7) * 160
            by = 100 + (idx // 7) * 35
            line(bx, by, 120, (120, 120, 120))
            line(bx, by + 22, 120, (120, 120, 120))
        # Add a 90x34 teal Approve button at x=1020..1110, y=186..220 -> center (1065, 203)
        for y in range(186, 220):
            line(1020, y, 90, (15, 130, 120))
        # Add a 90x34 red Reject button at x=1125..1215, y=186..220 -> center (1170, 203)
        for y in range(186, 220):
            line(1125, y, 90, (200, 45, 45))
        geo = ns["screen_geometry"](bytes(rgb), w, h)
        self.assertIn("buttons", geo)
        self.assertTrue(any(abs(x - 1065) <= 2 and abs(y - 203) <= 2 for x, y in geo["buttons"]), geo)
        self.assertTrue(any(abs(x - 1170) <= 2 and abs(y - 203) <= 2 for x, y in geo["buttons"]), geo)
        hint = geometry_hint(geo, w, h)
        self.assertIn("Possible button centers", hint)
        self.assertIn("(1065, 203)", hint)
        self.assertIn("(1170, 203)", hint)
        self.assertNotIn("textarea centers", hint)

    def test_ui_act_normalizes_placeholder_expected_after_and_key_shortcuts_in_type(self):
        from team_agent.agent import _tool_arguments

        a1 = _tool_arguments("ui.act", json.dumps({
            "target": "erp:/admin/chung-tu", "action": "click",
            "value": json.dumps({"form_requests": [{"path": "/a", "method": "POST", "data": {}}]}),
            "expected_before": "Đề nghị thanh toán", "expected_after": "requests_submitted", "operation_id": "op1",
        }))
        self.assertEqual(a1["expected_after"], "screen_changed")
        a2 = _tool_arguments("ui.act", json.dumps({
            "target": "gui.local:desktop", "action": "type", "value": "ctrl+a",
            "expected_before": "s1", "expected_after": "state_changed", "operation_id": "op2",
        }))
        self.assertEqual(a2["action"], "key")
        self.assertEqual(a2["expected_after"], "screen_changed")

    async def test_gui_local_auto_disambiguates_miscounted_operation_id_for_different_action(self):
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = "Mở Chromium tại http://gui.local:8000 để xử lý đơn và ghi `/app/output/answer.json`."
        def resp(rid, calls=None, content=None):
            return SimpleNamespace(
                id=rid, model="fake-model", usage=SimpleNamespace(total_tokens=10),
                choices=[SimpleNamespace(
                    finish_reason="tool_calls" if calls else "stop",
                    message=SimpleNamespace(content=content, tool_calls=list(calls or [])),
                )],
            )
        def mkc(cid, name, args):
            return SimpleNamespace(id=cid, type="function", function=SimpleNamespace(name=name, arguments=json.dumps(args)))

        responses = [
            resp("r1", calls=[mkc("c1", "ui_observe", {"target": "gui.local:desktop"})]),
            resp("r2", calls=[mkc("c2", "ui_act", {"target": "gui.local:desktop", "action": "click", "value": "200,300", "expected_before": "gui.local|screen:s1", "expected_after": "screen_changed", "operation_id": "step-1"})]),
            resp("r3", calls=[mkc("c3", "ui_act", {"target": "gui.local:desktop", "action": "click", "value": "400,500", "expected_before": "gui.local|screen:s2", "expected_after": "screen_changed", "operation_id": "step-1"})]),
            resp("r4", calls=[mkc("c4", "ui_act", {"target": "gui.local:desktop", "action": "click", "value": "200,300", "expected_before": "gui.local|screen:s3", "expected_after": "screen_changed", "operation_id": "step-1"})]),
            resp("r5", content="stop"),
        ]
        seen_ops = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                return responses.pop(0) if responses else resp("r-end", content="stop")
        class FakeEnv:
            async def exec(self, command, timeout_sec):
                return 0, "", ""
        async def fake_ui(req, ctx):
            if req.args.tool == "ui.act":
                seen_ops.append((req.args.operation_id, req.args.value))
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "screen_changed", "page_state": f"gui.local|screen:s{len(seen_ops)+1}",
                                    "operation_id": req.args.operation_id, "verified": True},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "gui.local|screen:s1", "page_state": "gui.local|screen:s1", "elements": []},
                          evidence=["ok"], error=None)

        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(adapter, {"ui": fake_ui}, trajectory=trajectory)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), SimpleNamespace())
            evs = json.loads((Path(td) / "trajectory.json").read_text(encoding="utf-8"))["events"]
            tool_errs = [e["result"]["error"]["message"] for e in evs if e.get("type") == "tool" and not e["result"]["success"]]
            self.assertEqual(len(seen_ops), 2, seen_ops)
            self.assertEqual(seen_ops[0], ("step-1", "200,300"))
            self.assertTrue(seen_ops[1][0].startswith("step-1__") and seen_ops[1][1] == "400,500", seen_ops)
            self.assertTrue(any("duplicate operation_id" in m for m in tool_errs), tool_errs)


    def test_prompts_prevent_pdf_zoom_trap_and_open_dropdown_reclick_and_enforce_priority_order(self):
        from team_agent.core.prompts import build_system_prompt

        prof = TaskProfile.parse("Mở Chromium tại http://gui.local:8000 để xử lý đơn và ghi /app/output/answer.json")
        prompt = build_system_prompt(prof)
        self.assertIn("evaluate ALL eligibility/quota/limit conditions in priority order", prompt)
        self.assertIn('press "ctrl+0" then scroll', prompt)
        self.assertIn('If a dropdown popup is ALREADY OPEN on screen, omit "click"', prompt)
        self.assertIn('Your VERY FIRST tool call MUST be ui_observe(target="gui.local:desktop")', prompt)

    async def test_gui_type_unchanged_error_suggests_fields_json_macro(self):
        from team_agent.contracts import Request
        from team_agent.ui import handle as ui_handle

        class FakeCtx:
            sources = set()
            async def exec(self, cmd, timeout_ms):
                payload = {"ok": True, "state": "gui.local|screen:same123", "screen_hash": "same123", "screenshot_path": "/tmp/s.png", "elements": [], "evidence": "gui.local screen 1280x720 sha=same123"}
                return 0, json.dumps(payload), ""

        ctx = FakeCtx()
        obs = await ui_handle(Request(version="2.1", call_id="c-obs", timeout_ms=5000,
                                      args={"tool": "ui.observe", "target": "gui.local:desktop"}), ctx)
        self.assertTrue(obs.success, obs)
        act = await ui_handle(Request(version="2.1", call_id="c-type", timeout_ms=2000,
                                      args={"tool": "ui.act", "target": "gui.local:desktop", "action": "type",
                                            "value": "KH-4809", "expected_before": "gui.local|screen:same123",
                                            "expected_after": "screen_changed", "operation_id": "op-t1"}), ctx)
        self.assertFalse(act.success)
        self.assertIn('"fields"', act.error.message)

    def test_screen_geometry_detects_text_labeled_bright_red_and_teal_buttons_and_excludes_taskbar(self):
        from team_agent.core.screen import GEOMETRY_SCRIPT

        ns = {}
        exec(GEOMETRY_SCRIPT, ns)
        w, h = 1280, 720
        rgb = bytearray(b"\xff" * (3 * w * h))
        def fill_rect(x0, y0, rw, rh, c):
            row = bytes(c) * rw
            for yy in range(y0, y0 + rh):
                i = 3 * (w * yy + x0)
                rgb[i:i + rw * 3] = row
        # Teal button with white label text breaking the middle 14 rows
        fill_rect(1039, 186, 80, 32, (15, 118, 110))
        fill_rect(1055, 195, 48, 14, (255, 255, 255))
        # Bright red (#ef4444, R=239) button with white label text breaking middle 14 rows
        fill_rect(798, 527, 90, 32, (239, 68, 68))
        fill_rect(814, 536, 58, 14, (255, 255, 255))
        # OS taskbar box at y=694..716 (center y=705) must NOT be reported
        for yy in (694, 716):
            i = 3 * (w * yy + 160)
            rgb[i:i + 120 * 3] = bytes((120, 120, 120)) * 120
        geo = ns["screen_geometry"](bytes(rgb), w, h)
        self.assertTrue(any(abs(x - 1079) <= 2 and abs(y - 202) <= 2 for x, y in geo.get("buttons", [])), geo)
        self.assertTrue(any(abs(x - 843) <= 2 and abs(y - 543) <= 2 for x, y in geo.get("buttons", [])), geo)
        self.assertFalse(any(y >= 685 for _, y, _, _ in geo.get("boxes", [])), geo)

    def test_screen_geometry_detects_autofocused_2px_blue_ring_input_in_modal(self):
        from team_agent.core.screen import GEOMETRY_SCRIPT

        ns = {}
        exec(GEOMETRY_SCRIPT, ns)
        w, h = 1280, 720
        rgb = bytearray(b"\xff" * (3 * w * h))
        # Simulate an autofocused modal input at x=440..840 (span=400), y=287..319 (2px blue ring)
        for yy in (287, 288, 318, 319):
            i = 3 * (w * yy + 440)
            rgb[i:i + 400 * 3] = bytes((37, 99, 235)) * 400
        geo = ns["screen_geometry"](bytes(rgb), w, h)
        self.assertTrue(any(abs(x - 640) <= 2 and abs(y - 303) <= 2 for x, y, _, _ in geo.get("boxes", [])), geo)

if __name__ == "__main__":
    unittest.main()
