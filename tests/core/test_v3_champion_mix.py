"""TDD tests for V3.0 Champion Mix (v-pro retention, OCR routing, domain_hints, ping-pong fix, wrapup, doc count, worker params)."""
import json
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from team_agent.agent import TeamAgent
from team_agent.contracts import Request, Result
from team_agent.core import Core
from team_agent.core.budget import TokenBudget
from team_agent.core.domain_hints import for_instruction
from team_agent.core.harbor_adapter import HarborAdapter, _fallback_sort_key
from team_agent.core.trajectory import Trajectory
from team_agent import doc


def _ok_resp(rid, model="v-pro", tokens=60, content="ok", calls=None):
    return SimpleNamespace(
        id=rid,
        model=model,
        usage=SimpleNamespace(total_tokens=tokens),
        choices=[SimpleNamespace(
            finish_reason="tool_calls" if calls else "stop",
            message=SimpleNamespace(content=content, tool_calls=list(calls or [])),
        )],
    )


class _RL429(Exception):
    def __init__(self, msg="429", retry_after=None, extra_headers=None):
        super().__init__(msg)
        self.status_code = 429
        hdrs = dict(extra_headers or {})
        if retry_after is not None:
            hdrs["retry-after"] = str(retry_after)
        self.response = SimpleNamespace(status_code=429, headers=hdrs)


class V3ChampionMixTests(unittest.IsolatedAsyncioTestCase):
    def _adapter(self, gateway, model="v-pro", limit=100_000):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        trace = Trajectory(tmp.name)
        budget = TokenBudget(limit=limit, context_limit=64_000)
        return HarborAdapter(None, gateway, model, time.monotonic() + 200, budget, trace), trace

    async def test_vpro_clock_aligned_near_minute_rollover_waits_once_and_recovers(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if len(seen) == 1:
                raise _RL429("429", extra_headers={
                    "x-ratelimit-remaining-requests": "0",
                    "x-request-id": "req-abc",
                    "authorization": "Bearer SECRET_MUST_NOT_LOG",
                })
            return _ok_resp("ok-vpro", model="v-pro")

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, trace = self._adapter(gw)
        # 52.0s into the minute -> 8.5s until next minute bucket reset!
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro,v-flash,v-swift"}), \
                patch("team_agent.core.harbor_adapter.time.time", return_value=1700000032.0), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None) as slp:
            resp = await adapter.complete([{"role": "user", "content": "solve"}], max_tokens=256)
        self.assertEqual(resp.id, "ok-vpro")
        self.assertEqual(seen, ["v-pro", "v-pro"])
        self.assertEqual(adapter._consec_429.get("v-pro"), 0)
        self.assertNotIn("v-pro", adapter._model_cooldown)
        self.assertGreaterEqual(slp.await_args_list[0].args[0], 8.0)
        raw_trace = Path(trace.path).read_text(encoding="utf-8")
        self.assertNotIn("SECRET_MUST_NOT_LOG", raw_trace)
        err_ev = next(e for e in json.loads(raw_trace)["events"] if e["type"] == "model_error")
        self.assertEqual(err_ev["status_code"], 429)
        self.assertEqual(err_ev["rate_limit_headers"]["x-request-id"], "req-abc")

    async def test_vpro_mid_minute_429_cools_to_minute_boundary_and_rotates_to_vflash(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if kwargs["model"] == "v-pro":
                raise _RL429("429")
            return _ok_resp("ok-flash", model="v-flash")

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _ = self._adapter(gw)
        # Mid-minute (40.5s until reset): fails over IMMEDIATELY to v-flash (<1s sleep) with short <=20s v-pro cooldown.
        t0 = time.monotonic()
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro,v-flash,v-swift"}), \
                patch("team_agent.core.harbor_adapter.time.time", return_value=1700000000.0), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None) as slp:
            resp = await adapter.complete([{"role": "user", "content": "mid"}], max_tokens=256)
        self.assertEqual(resp.id, "ok-flash")
        self.assertEqual(seen, ["v-pro", "v-flash"])
        self.assertLess(slp.await_args_list[0].args[0], 1.0)
        self.assertGreaterEqual(adapter._model_cooldown["v-pro"] - t0, 11.0)
        self.assertLessEqual(adapter._model_cooldown["v-pro"] - t0, 13.5)

    async def test_api_timeout_error_rotates_immediately_to_vflash_on_attempt_zero(self):
        class APITimeoutError(Exception):
            pass

        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if kwargs["model"] == "v-pro":
                raise APITimeoutError("timed out")
            return _ok_resp("ok-fast-flash", model="v-flash")

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _ = self._adapter(gw)
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro,v-flash,v-swift"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            resp = await adapter.complete([{"role": "user", "content": "hi"}], max_tokens=256)
        self.assertEqual(resp.id, "ok-fast-flash")
        self.assertEqual(seen, ["v-pro", "v-flash"])

    async def test_same_y_allows_horizontal_sheet_tabs_on_fresh_screens(self):
        instr = "Mở LibreOffice Calc trên xvfb:99:current và duyệt đơn."
        def mkc(cid, name, args):
            return SimpleNamespace(id=cid, type="function", function=SimpleNamespace(name=name, arguments=json.dumps(args)))

        # 4 clicks alternating horizontal desktop tabs (y=747) even when revisiting tab screens -> ALL allowed!
        clicks = [("155,747", "s0"), ("39,747", "s1"), ("155,747", "s0"), ("39,747", "s1")]
        responses = [_ok_resp("r0", calls=[mkc("c0", "ui_observe", {"target": "xvfb:99:current"})])] + [
            _ok_resp(f"r{i}", calls=[mkc(f"c{i}", "ui_act", {
                "target": "xvfb:99:current", "action": "click", "value": xy,
                "expected_before": f"window:1|screen:{sh}", "expected_after": "screen_changed", "operation_id": f"op{i}",
            })])
            for i, (xy, sh) in enumerate(clicks, 1)
        ] + [_ok_resp("r-end", content="done")]
        dispatched = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                return responses.pop(0) if responses else _ok_resp("r-stop", content="done")
        async def fake_ui(req, ctx):
            if req.args.tool == "ui.act":
                dispatched.append(req.args.operation_id)
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "screen_changed", "page_state": f"window:1|screen:s{len(dispatched)}",
                                    "operation_id": req.args.operation_id, "verified": True},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "window:1|screen:s0", "elements": [{"id": "d", "role": "window", "text": "x"}]},
                          evidence=["ok"], error=None)
        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "v-pro"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(adapter, {"ui": fake_ui}, trajectory=trajectory)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro"}):
                await agent.run(instr, SimpleNamespace(), SimpleNamespace())
        self.assertEqual(dispatched, ["op1", "op2", "op3", "op4"])

    async def test_fallback_sort_key_always_prefers_vflash_over_vswift(self):
        for has_img in (False, True):
            ranked = sorted(["v-swift", "v-flash", "v-pro"], key=lambda m: _fallback_sort_key(m, has_img=has_img))
            self.assertEqual(ranked, ["v-pro", "v-flash", "v-swift"])

    async def test_infer_routes_small_ocr_to_vpro_and_large_to_vflash_with_temperature_zero(self):
        calls = []

        async def create(**kwargs):
            calls.append(dict(kwargs))
            return _ok_resp(f"ocr-{len(calls)}", model=kwargs["model"], content="extracted")

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _ = self._adapter(gw)
        async def fake_img(path, timeout_ms, **kw):
            return "data:image/png;base64,AA=="
        adapter._image_url = fake_img
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}):
            await adapter.infer("read invoice", ["/app/files/1.png", "/app/files/2.png"], 5000)
            await adapter.infer("read batch", ["/app/files/1.png", "/app/files/2.png", "/app/files/3.png"], 5000)
        self.assertEqual(calls[0]["model"], "v-pro")
        self.assertEqual(calls[0].get("reasoning_effort"), "low")
        self.assertNotIn("temperature", calls[0])
        self.assertIn("crossed-out vs valid entries", calls[0]["messages"][0]["content"])
        self.assertEqual(calls[1]["model"], "v-flash")
        self.assertEqual(calls[1].get("temperature"), 0.0)
        self.assertNotIn("reasoning_effort", calls[1])

    async def test_domain_hints_selection_and_system_prompt_injection(self):
        self.assertEqual(for_instruction("short"), "")
        h = for_instruction("Đối chiếu 3 chiều PO, phiếu nhận hàng và hóa đơn viết tay bằng chữ rồi gửi email phản hồi.")
        self.assertIn("[Domain checklist", h)
        self.assertLessEqual(h.count("[Domain checklist"), 2)

        seen_sys = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                seen_sys.append(kwargs["messages"][0]["content"])
                return _ok_resp("r0", content="done")
        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "v-pro"
            agent.logs_dir = Path(td)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro"}):
                await agent.run("Phân tích nhật ký .log theo múi giờ UTC+7 và ghi /app/output/answer.json", SimpleNamespace(), SimpleNamespace())
        self.assertIn("Logs / Backups / Config / PII", seen_sys[0])

    async def test_ping_pong_allows_body_batch_list_clicks_on_fresh_screens_but_blocks_revisited_screens(self):
        instr = "Duyệt đơn nghỉ phép trên Chromium tại http://gui.local:8000."
        def mkc(cid, name, args):
            return SimpleNamespace(id=cid, type="function", function=SimpleNamespace(name=name, arguments=json.dumps(args)))

        # 5 alternating clicks in body (y > 135) on 5 BRAND-NEW screen hashes -> must ALL succeed!
        clicks = [("300,260", "s0"), ("520,480", "s1"), ("301,261", "s2"), ("521,479", "s3"), ("300,260", "s4")]
        responses = [_ok_resp("r0", calls=[mkc("c0", "ui_observe", {"target": "gui.local:desktop"})])] + [
            _ok_resp(f"r{i}", calls=[mkc(f"c{i}", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": xy,
                "expected_before": f"gui.local|screen:{sh}", "expected_after": "screen_changed", "operation_id": f"op{i}",
            })])
            for i, (xy, sh) in enumerate(clicks, 1)
        ] + [_ok_resp("r-end", content="done")]
        dispatched = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                return responses.pop(0) if responses else _ok_resp("r-stop", content="done")
        async def fake_ui(req, ctx):
            if req.args.tool == "ui.act":
                dispatched.append(req.args.operation_id)
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "screen_changed", "page_state": f"gui.local|screen:s{len(dispatched)}",
                                    "operation_id": req.args.operation_id, "verified": True},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "gui.local|screen:s0", "elements": [{"id": "d", "role": "window", "text": "x"}]},
                          evidence=["ok"], error=None)
        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "v-pro"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(adapter, {"ui": fake_ui}, trajectory=trajectory)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro"}):
                await agent.run(instr, SimpleNamespace(), SimpleNamespace())
        self.assertEqual(dispatched, ["op1", "op2", "op3", "op4", "op5"])

        # Same body clicks but revisiting the EXACT same 2 screen hashes -> must BLOCK on op5!
        revisit_clicks = [("300,260", "sA"), ("520,480", "sB"), ("300,260", "sA"), ("520,480", "sB"), ("300,260", "sA")]
        responses2 = [_ok_resp("r0", calls=[mkc("c0", "ui_observe", {"target": "gui.local:desktop"})])] + [
            _ok_resp(f"r{i}", calls=[mkc(f"c{i}", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": xy,
                "expected_before": f"gui.local|screen:{sh}", "expected_after": "screen_changed", "operation_id": f"op{i}",
            })])
            for i, (xy, sh) in enumerate(revisit_clicks, 1)
        ] + [_ok_resp("r-end", content="done")]
        dispatched2 = []
        class FakeGW2:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                return responses2.pop(0) if responses2 else _ok_resp("r-stop", content="done")
        async def fake_ui2(req, ctx):
            if req.args.tool == "ui.act":
                dispatched2.append(req.args.operation_id)
                nxt = "sB" if len(dispatched2) % 2 == 1 else "sA"
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "screen_changed", "page_state": f"gui.local|screen:{nxt}",
                                    "operation_id": req.args.operation_id, "verified": True},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "gui.local|screen:sA", "elements": [{"id": "d", "role": "window", "text": "x"}]},
                          evidence=["ok"], error=None)
        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW2()
            agent.model_name = "v-pro"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(adapter, {"ui": fake_ui2}, trajectory=trajectory)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro"}):
                await agent.run(instr, SimpleNamespace(), SimpleNamespace())
            self.assertEqual(dispatched2, ["op1", "op2", "op3", "op4"])
            evs = json.loads((Path(td) / "trajectory.json").read_text(encoding="utf-8"))["events"]
            errs = [e["result"]["error"]["message"] for e in evs if e.get("type") == "tool" and not e["result"]["success"]]
            self.assertTrue(any("PING-PONG LOOP" in m for m in errs), errs)

    async def test_wrapup_checkpoint_emits_once_when_budget_low(self):
        instr = "Tính tổng dữ liệu và ghi `/app/output/answer.json`."
        def mkc(cid, name, args):
            return SimpleNamespace(id=cid, type="function", function=SimpleNamespace(name=name, arguments=json.dumps(args)))
        seen_msgs = []
        turn = {"n": 0}
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                turn["n"] += 1
                seen_msgs.append(list(kwargs["messages"]))
                if turn["n"] <= 6:
                    return _ok_resp(f"r{turn['n']}", tokens=40_000, calls=[
                        mkc(f"c{turn['n']}", "data_inspect", {"path": "/app/files/a.csv"})
                    ])
                return _ok_resp("r-done", tokens=100, content="done")
        async def fake_data(req, ctx):
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"summary": "ok", "sample": []}, evidence=["ok"], error=None)
        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "v-pro"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(adapter, {"data": fake_data}, trajectory=trajectory)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro", "TEAM_TOKEN_LIMIT": "350000"}):
                await agent.run(instr, SimpleNamespace(), SimpleNamespace())
        wrapups = [
            m["content"] for m in seen_msgs[-1]
            if m.get("role") == "user" and isinstance(m.get("content"), str) and "Budget/time checkpoint" in m["content"]
        ]
        self.assertEqual(len(wrapups), 1)

    async def test_repeated_doc_extract_blocked_after_second_extraction_of_same_file(self):
        instr = "Đọc hóa đơn và ghi `/app/output/answer.json`."
        def mkc(cid, name, args):
            return SimpleNamespace(id=cid, type="function", function=SimpleNamespace(name=name, arguments=json.dumps(args)))
        responses = [
            _ok_resp("r1", calls=[mkc("c1", "doc_extract", {"path": "/app/files/a.png", "fields": ["text"]})]),
            _ok_resp("r2", calls=[mkc("c2", "doc_extract", {"path": "/app/files/a.png", "fields": ["total"]})]),
            _ok_resp("r3", calls=[mkc("c3", "doc_extract", {"path": "/app/files/a.png", "fields": ["blur"]})]),
            _ok_resp("r4", content="done"),
        ]
        dispatched = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                return responses.pop(0) if responses else _ok_resp("r-stop", content="done")
        async def fake_doc(req, ctx):
            dispatched.append(req.args.path)
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"values": {req.args.fields[0]: "ok"}, "uncertain": []},
                          evidence=[req.args.path + "#p1"], error=None)
        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "v-pro"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(adapter, {"doc": fake_doc}, trajectory=trajectory)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro"}):
                await agent.run(instr, SimpleNamespace(), SimpleNamespace())
            self.assertEqual(len(dispatched), 2)
            evs = json.loads((Path(td) / "trajectory.json").read_text(encoding="utf-8"))["events"]
            errs = [e["result"]["error"]["message"] for e in evs if e.get("type") == "tool" and not e["result"]["success"]]
            self.assertTrue(any("REPEATED DOC_EXTRACT BLOCKED" in m for m in errs), errs)

    async def test_gui_429_mid_reset_12s_does_not_stall_12s_unlike_text(self):
        seen = []
        async def create(**kwargs):
            seen.append(kwargs["model"])
            if kwargs["model"] == "v-pro":
                raise _RL429("429")
            return _ok_resp("ok-flash", model="v-flash")
        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _ = self._adapter(gw)
        vis_msgs = [{"role": "user", "content": [
            {"type": "text", "text": "screen"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
        ]}]
        # GUI turn (has_img=True): NEVER stalls on v-pro 429 even when 5s from minute reset; instant <1s failover to v-flash + 10s cooldown!
        t0 = time.monotonic()
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro,v-flash,v-swift"}), \
                patch("team_agent.core.harbor_adapter.time.time", return_value=1700000035.0), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None) as slp:
            resp = await adapter.complete(vis_msgs, max_tokens=256)
        self.assertEqual(resp.id, "ok-flash")
        self.assertEqual(seen, ["v-pro", "v-flash"])
        self.assertLess(slp.await_args_list[0].args[0], 1.0)
        self.assertLessEqual(adapter._model_cooldown["v-pro"] - t0, 11.0)

    async def test_api_timeout_rotates_through_all_three_models_without_skipping_vflash(self):
        class APITimeoutError(Exception):
            pass

        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if kwargs["model"] in ("v-swift", "v-pro"):
                raise APITimeoutError("hung")
            return _ok_resp("ok-vflash-3rd", model="v-flash")

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _ = self._adapter(gw, model="v-swift")
        # Simulate v-flash having an older consec_429=1 whose cooldown already expired!
        adapter._consec_429["v-flash"] = 1
        adapter._model_cooldown["v-flash"] = time.monotonic() - 1.0
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro,v-flash,v-swift"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            resp = await adapter.complete([{"role": "user", "content": "hi"}], max_tokens=256)
        self.assertEqual(resp.id, "ok-vflash-3rd")
        self.assertEqual(seen, ["v-swift", "v-pro", "v-flash"])

    def test_web_download_rejects_mistaken_destination_path_second_argument(self):
        from team_agent.data.worker import WORKER
        ns = {}
        # Compile & inspect _web_download guard directly
        import ast
        tree = ast.parse(WORKER)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_web_download")
        mod = ast.Module(body=[fn], type_ignores=[])
        exec(compile(mod, "<worker>", "exec"), ns)
        with self.assertRaises(ValueError) as cm:
            ns["_web_download"]("http://mail.local:8080/tep/a.pdf", "/app/output/a.pdf")
        self.assertIn("RETURNS the saved", str(cm.exception))

    async def test_repeated_unchanged_gui_drag_blocked_after_second_miss(self):
        instr = "Duyệt phiếu chi trên xvfb:99:current."
        def mkc(cid, name, args):
            return SimpleNamespace(id=cid, type="function", function=SimpleNamespace(name=name, arguments=json.dumps(args)))
        responses = [
            _ok_resp("r0", calls=[mkc("c0", "ui_observe", {"target": "xvfb:99:current"})]),
            _ok_resp("r1", calls=[mkc("c1", "ui_act", {"target": "xvfb:99:current", "action": "drag", "value": "700,755->950,755", "expected_before": "window:1|screen:s0", "expected_after": "screen_changed", "operation_id": "op1"})]),
            _ok_resp("r2", calls=[mkc("c2", "ui_act", {"target": "xvfb:99:current", "action": "drag", "value": "700,758->950,758", "expected_before": "window:1|screen:s0", "expected_after": "screen_changed", "operation_id": "op2"})]),
            _ok_resp("r3", calls=[mkc("c3", "ui_act", {"target": "xvfb:99:current", "action": "drag", "value": "700,760->950,760", "expected_before": "window:1|screen:s0", "expected_after": "screen_changed", "operation_id": "op3"})]),
            _ok_resp("r4", content="done"),
        ]
        dispatched = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                return responses.pop(0) if responses else _ok_resp("r-stop", content="done")
        async def fake_ui(req, ctx):
            if req.args.tool == "ui.act":
                dispatched.append(req.args.operation_id)
                from team_agent.contracts import Failure
                return Result(version="2.1", call_id=req.call_id, success=False,
                              data={}, evidence=[], error=Failure(code="VERIFY_FAILED", message="screen unchanged after GUI drag", retryable=False))
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "window:1|screen:s0", "elements": []}, evidence=["ok"], error=None)
        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "v-pro"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(adapter, {"ui": fake_ui}, trajectory=trajectory)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro"}):
                await agent.run(instr, SimpleNamespace(), SimpleNamespace())
            self.assertEqual(dispatched, ["op1", "op2"])
            evs = json.loads((Path(td) / "trajectory.json").read_text(encoding="utf-8"))["events"]
            errs = [e["result"]["error"]["message"] for e in evs if e.get("type") == "tool" and not e["result"]["success"]]
            self.assertTrue(any("REPEATED DRAG FAILED" in m for m in errs), errs)

    async def test_gui_local_blocks_retyping_same_long_compose_body_twice(self):
        instr = "Gửi email đề xuất trên Chromium tại http://gui.local:8000."
        def mkc(cid, name, args):
            return SimpleNamespace(id=cid, type="function", function=SimpleNamespace(name=name, arguments=json.dumps(args)))
        body = "Kính gửi Trưởng phòng Mua sắm, đề xuất chọn NCC-B với tổng giá trị 52531200 đồng."
        responses = [
            _ok_resp("r0", calls=[mkc("c0", "ui_observe", {"target": "gui.local:desktop"})]),
            _ok_resp("r1", calls=[mkc("c1", "ui_act", {"target": "gui.local:desktop", "action": "type", "value": body, "expected_before": "gui.local|screen:s0", "expected_after": "screen_changed", "operation_id": "op1"})]),
            _ok_resp("r2", calls=[mkc("c2", "ui_act", {"target": "gui.local:desktop", "action": "type", "value": body, "expected_before": "gui.local|screen:s1", "expected_after": "screen_changed", "operation_id": "op2"})]),
            _ok_resp("r3", content="done"),
        ]
        dispatched = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                return responses.pop(0) if responses else _ok_resp("r-stop", content="done")
        async def fake_ui(req, ctx):
            if req.args.tool == "ui.act":
                dispatched.append(req.args.operation_id)
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "screen_changed", "page_state": f"gui.local|screen:s{len(dispatched)}", "operation_id": req.args.operation_id, "verified": True},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "gui.local|screen:s0", "elements": []}, evidence=["ok"], error=None)
        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "v-pro"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(adapter, {"ui": fake_ui}, trajectory=trajectory)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro"}):
                await agent.run(instr, SimpleNamespace(), SimpleNamespace())
            self.assertEqual(dispatched, ["op1"])
            evs = json.loads((Path(td) / "trajectory.json").read_text(encoding="utf-8"))["events"]
            errs = [e["result"]["error"]["message"] for e in evs if e.get("type") == "tool" and not e["result"]["success"]]
            self.assertTrue(any("REPEATED BODY TYPE BLOCKED" in m for m in errs), errs)

    async def test_data_write_emits_valid_evidence_status_hint_for_qa_verify(self):
        instr = "Chọn một nhà cung cấp hợp lệ có tổng giá thấp nhất và ghi `/app/output/answer.json`."
        def mkc(cid, name, args):
            return SimpleNamespace(id=cid, type="function", function=SimpleNamespace(name=name, arguments=json.dumps(args)))
        seen_tool_msgs = []
        responses = [
            _ok_resp("r1", calls=[mkc("c1", "data_write", {"path": "/app/output/answer.json", "content": {"de_xuat": "NCC-B"}})]),
            _ok_resp("r2", content="done"),
        ]
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                for m in kwargs["messages"]:
                    if m.get("role") == "tool":
                        seen_tool_msgs.append(m["content"])
                return responses.pop(0) if responses else _ok_resp("r-stop", content="done")
        async def fake_data(req, ctx):
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"path": "/app/output/answer.json", "verified": True},
                          evidence=["Read back answer.json; output verified"], error=None)
        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "v-pro"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(adapter, {"data": fake_data}, trajectory=trajectory)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro"}):
                await agent.run(instr, SimpleNamespace(), SimpleNamespace())
        self.assertTrue(any("instruction:" in s and "Call qa_verify directly" in s for s in seen_tool_msgs), seen_tool_msgs)

    async def test_gui_local_blocks_duplicate_fields_json_macro_and_resets_click_loop_after_type(self):
        instr = "Gửi email đề xuất trên Chromium tại http://gui.local:8000."
        def mkc(cid, name, args):
            return SimpleNamespace(id=cid, type="function", function=SimpleNamespace(name=name, arguments=json.dumps(args)))
        macro = json.dumps({"fields": [{"x": 495, "y": 425, "text": "truong.phong@hoabinh.vn"}, {"x": 495, "y": 470, "text": "Re: [M-501]"}]})
        responses = [
            _ok_resp("r0", calls=[mkc("c0", "ui_observe", {"target": "gui.local:desktop"})]),
            _ok_resp("r1", calls=[mkc("c1", "ui_act", {"target": "gui.local:desktop", "action": "type", "value": macro, "expected_before": "gui.local|screen:s0", "expected_after": "screen_changed", "operation_id": "op1"})]),
            _ok_resp("r2", calls=[mkc("c2", "ui_act", {"target": "gui.local:desktop", "action": "type", "value": macro, "expected_before": "gui.local|screen:s1", "expected_after": "screen_changed", "operation_id": "op2"})]),
            _ok_resp("r3", calls=[mkc("c3", "ui_act", {"target": "gui.local:desktop", "action": "click", "value": "628,500", "expected_before": "gui.local|screen:s1", "expected_after": "screen_changed", "operation_id": "op3"})]),
            _ok_resp("r4", calls=[mkc("c4", "ui_act", {"target": "gui.local:desktop", "action": "type", "value": "M-501", "expected_before": "gui.local|screen:s2", "expected_after": "screen_changed", "operation_id": "op4"})]),
            _ok_resp("r5", calls=[mkc("c5", "ui_act", {"target": "gui.local:desktop", "action": "click", "value": "628,500", "expected_before": "gui.local|screen:s3", "expected_after": "screen_changed", "operation_id": "op5"})]),
            _ok_resp("r6", calls=[mkc("c6", "ui_act", {"target": "gui.local:desktop", "action": "type", "value": "M-502", "expected_before": "gui.local|screen:s4", "expected_after": "screen_changed", "operation_id": "op6"})]),
            _ok_resp("r7", calls=[mkc("c7", "ui_act", {"target": "gui.local:desktop", "action": "click", "value": "628,500", "expected_before": "gui.local|screen:s5", "expected_after": "screen_changed", "operation_id": "op7"})]),
            _ok_resp("r8", content="done"),
        ]
        dispatched = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                return responses.pop(0) if responses else _ok_resp("r-stop", content="done")
        async def fake_ui(req, ctx):
            if req.args.tool == "ui.act":
                dispatched.append(req.args.operation_id)
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "screen_changed", "page_state": f"gui.local|screen:s{len(dispatched)}", "operation_id": req.args.operation_id, "verified": True},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "gui.local|screen:s0", "elements": []}, evidence=["ok"], error=None)
        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "v-pro"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(adapter, {"ui": fake_ui}, trajectory=trajectory)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro"}):
                await agent.run(instr, SimpleNamespace(), SimpleNamespace())
            # op2 blocked as duplicate macro, while op3/op5/op7 clicks with type in between all succeed!
            self.assertEqual(dispatched, ["op1", "op3", "op4", "op5", "op6", "op7"])

    async def test_doc_extract_surfaces_exact_pdf_page_count_on_range_error(self):
        class FakeCtx:
            async def exec(self, command, timeout_ms):
                return 0, json.dumps({"error": "range", "count": 9}), ""
            async def infer(self, prompt, images, timeout_ms):
                return "{}"
        req = Request(version="2.1", call_id="c1", timeout_ms=5000,
                      args={"tool": "doc.extract", "path": "/app/files/long.pdf", "fields": ["text"]})
        res = await doc.handle(req, FakeCtx())
        self.assertFalse(res.success)
        self.assertIn("document has 9 page(s)", res.error.message)



    async def test_transient_virtual_key_expired_400_retries_and_fails_over(self):
        class BadRequestError(Exception):
            status_code = 400

        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if len(seen) <= 2:
                raise BadRequestError(
                    'Error code: 400 - {"error":{"code":"IDG-00000418","message":"Virtual key expired","type":"PolicyViolationError"}}'
                )
            return _ok_resp("ok-after-vkey", model=kwargs["model"])

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _ = self._adapter(gw)
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro,v-flash,v-swift"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None) as slp:
            resp = await adapter.complete([{"role": "user", "content": "hi"}], max_tokens=256)
        self.assertEqual(resp.id, "ok-after-vkey")
        self.assertEqual(seen, ["v-pro", "v-flash", "v-swift"])
        self.assertTrue(all(call.args[0] <= 1.0 for call in slp.await_args_list))

    async def test_real_400_bad_request_is_not_retried(self):
        class BadRequestError(Exception):
            status_code = 400

        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            raise BadRequestError("Error code: 400 - maximum context length exceeded")

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _ = self._adapter(gw)
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro,v-flash,v-swift"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            with self.assertRaises(BadRequestError):
                await adapter.complete([{"role": "user", "content": "hi"}], max_tokens=256)
        self.assertEqual(seen, ["v-pro"])


    def test_compact_triggers_at_26k_and_preserves_completed_ops_in_note(self):
        from team_agent.core.hybrid import RunState, TaskProfile
        prof = TaskProfile.parse("Duyệt trên http://shop.local:8080/erp và ghi /app/output/answer.json")
        st = RunState(prof)
        st.actions.update({"close_yc1671", "close_yc1675", "apply_promo_57398"})
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}]
        for i in range(45):
            tid = f"t{i}"
            msgs.append({"role": "assistant", "content": f"Step {i} " + ("x" * 700), "tool_calls": [
                {"id": tid, "type": "function", "function": {"name": "data_run", "arguments": "{}"}}
            ]})
            msgs.append({"role": "tool", "tool_call_id": tid, "content": json.dumps({
                "success": True, "data": {"result": {"row": i, "payload": "z" * 1600}}
            })})
        out = st.compact(msgs)
        self.assertLess(len(out), len(msgs))
        note = out[2]["content"]
        self.assertIn("Completed ops (DO NOT repeat)", note)
        self.assertIn("close_yc1671", note)
        self.assertIn("apply_promo_57398", note)


    async def test_v313_vpro_text_timeout_70s_and_gui_timeout_50s(self):
        seen = []

        async def create(**kwargs):
            seen.append((kwargs["model"], kwargs["timeout"]))
            return _ok_resp(f"ok-{len(seen)}", model=kwargs["model"])

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _ = self._adapter(gw)
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro,v-flash,v-swift"}):
            await adapter.complete([{"role": "user", "content": "write python"}], max_tokens=256)
            await adapter.complete([{"role": "user", "content": [{"type": "text", "text": "gui"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}], max_tokens=256)
        self.assertEqual(seen[0], ("v-pro", 70.0))
        self.assertEqual(seen[1], ("v-pro", 50.0))

    async def test_v312_vpro_text_retains_at_14s_before_minute_reset_and_short_streak1_cooldown(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if len(seen) == 1:
                raise _RL429("429")
            return _ok_resp("ok-retained", model="v-pro")

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _ = self._adapter(gw)
        # 46.5s into minute -> 14.0s until reset -> text turn MUST wait & retain v-pro!
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro,v-flash,v-swift"}),                 patch("team_agent.core.harbor_adapter.time.time", return_value=1700000026.5),                 patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None) as slp:
            resp = await adapter.complete([{"role": "user", "content": "compute ledger"}], max_tokens=256)
        self.assertEqual(resp.id, "ok-retained")
        self.assertEqual(seen, ["v-pro", "v-pro"])
        self.assertGreaterEqual(slp.await_args_list[0].args[0], 13.5)

        # Single-429 mid-minute cooldown stays short (<=13.5s) while persistent streak 6 caps at 90s
        async def always_429_pro(**kwargs):
            if kwargs["model"] == "v-pro":
                raise _RL429("429")
            return _ok_resp("ok-fb", model=kwargs["model"])

        gw2 = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=always_429_pro)))
        adapter2, _ = self._adapter(gw2)
        t0 = time.monotonic()
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro,v-flash,v-swift"}),                 patch("team_agent.core.harbor_adapter.time.time", return_value=1700000000.0),                 patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            await adapter2.complete([{"role": "user", "content": "mid"}], max_tokens=256)
        self.assertLessEqual(adapter2._model_cooldown["v-pro"] - t0, 13.5)

    async def test_v312_ocr_prompt_requires_numeric_vs_vietnamese_words_crosscheck(self):
        prompts_seen = []

        class FakeCtx:
            async def exec(self, cmd, timeout_ms):
                return 0, json.dumps({"pages": [[1, "", True]], "count": 1}), ""

            async def infer(self, prompt, images, timeout_ms):
                prompts_seen.append(prompt)
                return "[Page 1]\nSố tiền: 110.000 đ (Một trăm mười nghìn đồng)"

        req = Request(
            version="2.1",
            call_id="ocr-v312",
            timeout_ms=10_000,
            args={"tool": "doc.extract", "path": "/app/files/phieu_thu.png", "fields": ["text"]},
        )
        res = await doc.handle(req, FakeCtx())
        self.assertTrue(res.success)
        self.assertTrue(prompts_seen)
        self.assertIn("Viết bằng chữ", prompts_seen[0])
        self.assertIn("drop a zero", prompts_seen[0])

    def test_v312_domain_hints_cover_backup_date_sort_config_completeness_cutoff_and_quotes(self):
        h_cfg = for_instruction("Cập nhật cấu hình /app/config/ và khôi phục sao lưu .tar.gz từ /app/backup/")
        self.assertIn("DD/MM/YYYY", h_cfg)
        self.assertIn("unchanged", h_cfg)
        h_inv = for_instruction("Kiểm kê tồn kho và điều chỉnh chốt sổ ngày kiểm kê")
        self.assertIn("post_cutoff_inbound", h_inv)
        h_xls = for_instruction("Tổng hợp sổ chi trong /app/files/data.xlsx và kiểm tra chi hộ")
        self.assertIn("chi hộ", h_xls)
        self.assertIn("VND", h_xls)
        h_mail = for_instruction("Trả lời thư báo giá qua mail.local và đối chiếu đơn hàng")
        self.assertIn("quote-only", h_mail)

    def test_v312_base_prompt_requires_programmatic_consistency_and_stays_under_5000(self):
        from team_agent.core.hybrid import TaskProfile
        from team_agent.core.prompts import build_system_prompt
        prof = TaskProfile.parse("Đọc /app/files/data.csv và ghi /app/output/answer.json")
        prompt = build_system_prompt(prof)
        self.assertIn("self-contradictions", prompt)
        self.assertIn("all required/unchanged files", prompt)
        self.assertLess(len(prompt), 5000)

if __name__ == "__main__":
    unittest.main()
