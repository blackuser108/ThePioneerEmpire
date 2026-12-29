"""Regression tests for D5 fixes: web_download, binary PDF/PNG web observe, Vietnamese query URL encoding, gui save_shot."""
import http.server
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from team_agent.agent import _tool_arguments
from team_agent.ui.driver import DRIVER_SOURCE


def _load_driver():
    ns = {}
    exec(DRIVER_SOURCE, ns)
    return ns


class D5WebAndDriverTests(unittest.TestCase):
    def test_vietnamese_query_params_encoded_and_allowed(self):
        ns = _load_driver()
        payload = {"channel": "shop", "record_id": "/quan-ly/chung-tu-kho?ma_don=PO-2100&loai_phieu=Nhập kho"}
        url = ns["_web_url"](payload)
        self.assertNotIn(" ", url)
        self.assertTrue(url.isascii(), url)
        self.assertTrue(ns["_is_allowed_url"](url, payload))

    def test_web_observe_saves_binary_pdf_attachment(self):
        ns = _load_driver()
        pdf_bytes = b"%PDF-1.4\n%fake\n1 0 obj\n<<>>\nendobj\n"

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(pdf_bytes)))
                self.end_headers()
                self.wfile.write(pdf_bytes)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory(prefix="att_") as td:
                # Redirect TEAM_UI_TMP_DIR only if inside /tmp on POSIX; otherwise test via mocked _http_req
                orig_http = ns["_http_req"]
                ns["_http_req"] = lambda *a, **kw: (200, "application/pdf", pdf_bytes)
                tmp_target = "/tmp" if os.name != "nt" else td
                env_patch = {
                    "TEAM_WEB_BASE_URLS": json.dumps({"mail": f"http://127.0.0.1:{port}"}),
                    "TEAM_UI_TMP_DIR": "/tmp/d5_test_att" if os.name != "nt" else "/tmp",
                }
                if os.name == "nt":
                    # On Windows check _web_url & _is_allowed_url without touching /tmp
                    pass
                else:
                    with patch.dict(os.environ, env_patch):
                        res = ns["_handle_web"]({
                            "op": "observe",
                            "channel": "mail",
                            "record_id": "/erp/dinh-kem?ten=thu.pdf",
                            "allowed_hosts": ["127.0.0.1"],
                        }, 5.0)
                    self.assertNotIn("error", res, res)
                    self.assertTrue(res["state"].startswith("attachment:/tmp/d5_test_att/web_att_"), res)
                    saved = res["state"].partition(":")[2]
                    self.assertEqual(Path(saved).read_bytes(), pdf_bytes)
                    Path(saved).unlink(missing_ok=True)
                ns["_http_req"] = orig_http
        finally:
            srv.shutdown()
            srv.server_close()

    def test_tool_arguments_pops_duplicate_top_level_data_run_keys(self):
        raw = json.dumps({
            "engine": "python",
            "operation": "transform",
            "params": {"operation": "transform", "code": "result = 1"},
        })
        parsed = _tool_arguments("data.run", raw)
        self.assertNotIn("operation", parsed)
        self.assertEqual(parsed["params"]["operation"], "transform")
        self.assertEqual(parsed["task"], "transform")




class D5Round2Tests(unittest.TestCase):
    def test_stringified_copy_parsed_for_pdf_with_source(self):
        raw = json.dumps({
            "path": "/app/output/ho_so_du_thau/01.pdf",
            "source": "/app/ho_so/tl_100_01.pdf",
            "content": '{"operation": "copy"}',
        })
        parsed = _tool_arguments("data.write", raw)
        self.assertEqual(parsed["content"], {"operation": "copy"})

    def test_copy_batch_allowed_and_validated_in_copy_dirs(self):
        from types import SimpleNamespace
        from team_agent.core.hybrid import RunState, TaskProfile

        prof = TaskProfile.parse("Sao chép vào /app/output/ho_so_du_thau/<tên tệp> và ghi /app/output/answer.json")
        batch = {
            "path": "/app/output/ho_so_du_thau/batch",
            "content": {
                "operation": "copy_batch",
                "items": [{"source": "/app/ho_so/a.pdf", "path": "/app/output/ho_so_du_thau/01.pdf"}],
            },
        }
        prof.guard("data.write", batch)
        # Rejects nested or output-sourced item
        bad = {
            "path": "/app/output/ho_so_du_thau/batch",
            "content": {
                "operation": "copy_batch",
                "items": [{"source": "/app/output/evil.pdf", "path": "/app/output/ho_so_du_thau/01.pdf"}],
            },
        }
        with self.assertRaises(ValueError):
            prof.guard("data.write", bad)
        st = RunState(prof)
        ok = SimpleNamespace(success=True, data={"verified": True})
        st.record("data.write", batch, ok)
        st.record("data.write", {"path": "/app/output/answer.json", "content": {"ok": 1}}, ok)
        st.record("qa.verify", {"artifact": "/app/output/answer.json", "mode": "exact"},
                  SimpleNamespace(success=True, data={"verdict": "PASS"}))
        self.assertTrue(st.complete())

    def test_gui_edge_clamp(self):
        ns = _load_driver()
        self.assertEqual(ns["_build_gui_action"]("click", "273,724"), {"type": "click", "x": 273, "y": 719})



    def test_gui_local_multi_field_form_fill_sequence(self):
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
                res = ns["_handle_gui_local"]({
                    "op": "act",
                    "channel": "gui.local",
                    "allowed_hosts": ["127.0.0.1"],
                    "action": "type",
                    "value": json.dumps({
                        "fields": [
                            {"x": 400, "y": 210, "text": "a@b.vn"},
                            {"x": 400, "y": 270, "text": "Re: M-501"},
                        ],
                        "submit": {"x": 280, "y": 660},
                    }),
                }, 5.0)
        self.assertTrue(res.get("ok"), res)
        self.assertEqual([s["type"] for s in sent], ["click", "key", "key", "type", "click", "key", "key", "type", "click"])
        self.assertEqual(sent[3]["text"], "a@b.vn")
        self.assertEqual(sent[7]["text"], "Re: M-501")
        self.assertEqual((sent[-1]["x"], sent[-1]["y"]), (280, 660))

    def test_qa_accepts_downloaded_web_att_in_tmp(self):
        import asyncio
        from team_agent.contracts import Request
        from team_agent.qa import handle as qa_handle

        class Ctx:
            sources = {"/tmp/web_att_abc123.pdf"}
            copies = {}
            instruction = "Check attachment"

            async def exec(self, cmd, timeout_ms):
                if cmd == "test -f '/tmp/web_att_abc123.pdf'":
                    return 0, "", ""
                return 0, json.dumps({"ok": 1}), ""

        req = Request(
            version="2.1", call_id="c1", timeout_ms=5000,
            args={"tool": "qa.verify", "artifact": "/app/output/answer.json",
                  "expected": {"ok": 1}, "observed": {}, "evidence": ["/tmp/web_att_abc123.pdf"], "uncertain": []},
        )
        res = asyncio.run(qa_handle(req, Ctx()))
        self.assertEqual(res.data["verdict"], "PASS", res)



    def test_failed_ui_act_does_not_wipe_prior_succeeded_actions(self):
        from types import SimpleNamespace
        from team_agent.core.hybrid import RunState, TaskProfile

        prof = TaskProfile.parse("shop.local cập nhật đơn hàng và ghi /app/output/answer.json")
        st = RunState(prof)
        ok = SimpleNamespace(success=True, data={"verified": True})
        bad = SimpleNamespace(success=False, data={})
        st.record("ui.observe", {"target": "shop:/"}, SimpleNamespace(success=True, data={}))
        st.record("ui.act", {"target": "shop:/", "action": "click"}, ok)
        # A subsequent rejected ui.act (e.g. disallowed GET) must NOT erase the earlier mutation
        st.record("ui.act", {"target": "shop:/", "action": "click"}, bad)
        st.record("data.write", {"path": "/app/output/answer.json", "content": {"ok": 1}}, ok)
        st.record("qa.verify", {"artifact": "/app/output/answer.json", "mode": "exact"},
                  SimpleNamespace(success=True, data={"verdict": "PASS"}))
        st.record("qa.verify", {"artifact": "ui:shop:/", "mode": "subset"},
                  SimpleNamespace(success=True, data={"verdict": "PASS"}))
        self.assertTrue(st.complete())



    def test_assistant_record_preserves_gui_visual_notes_only_when_requested(self):
        from team_agent.agent import _assistant_record

        msg = {
            "content": None,
            "reasoning_content": "NCC-B: 7.680.000 đ/kiện, dấu đỏ hợp lệ, hiệu lực 19/05/2026.",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "ui_act", "arguments": "{}"}}],
        }
        plain = _assistant_record(msg)
        self.assertIsNone(plain["content"])
        kept = _assistant_record(msg, keep_notes=True)
        self.assertIn("NCC-B: 7.680.000", kept["content"])

    def test_spa_js_extractor_captures_dialog_fields_before_api_mutation(self):
        ns = _load_driver()
        js = "\n".join([
            "function renderOrder() {",
            '  const btn = dialog("Thêm dòng", [',
            '    { name: "sku", label: "Mã hàng" },',
            '    { name: "quantity", label: "Số lượng" }, { name: "unitPrice", label: "Đơn giá" }], "Thêm",',
            '    (v) => api(`/api/v1/orders/${enc}/lines`, v));',
            "}",
        ] + [f"// pad {i}" for i in range(400)] + [
            'dialog("Gửi thư", [{ name: "to" }, { name: "replyTo" }, { name: "subject" }, { name: "body" }],',
            '  "Gửi", (v) => api("/api/v1/mails", v));',
        ])
        ns["_http_req"] = lambda url, **kw: (200, "application/javascript", js.encode("utf-8"))
        res = ns["_handle_web"]({
            "op": "observe",
            "channel": "shop",
            "record_id": "/assets/app.js",
            "allowed_hosts": ["shop.local"],
        }, 5.0)
        self.assertIn('name: "sku"', res["text"])
        self.assertIn('name: "replyTo"', res["text"])
        self.assertIn("/api/v1/mails", res["text"])

    def test_compact_preserves_spa_script_blueprint_beyond_2200_chars(self):
        from team_agent.core.hybrid import RunState, TaskProfile

        prof = TaskProfile.parse("Xử lý tại http://shop.local:8080/ và ghi /app/output/answer.json")
        st = RunState(prof)
        big_script = "API_PATHS: []\n" + ("x" * 9000) + "\nTAIL_MAIL_ENDPOINT"
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            {"role": "tool", "tool_call_id": "c1", "content": json.dumps({
                "success": True,
                "data": {"state": "script:/assets/app.js", "elements": [], "text": big_script},
            })},
        ] + [{"role": "assistant", "content": f"step {i}"} for i in range(8)]
        compacted = st.compact(msgs)
        self.assertIn("TAIL_MAIL_ENDPOINT", compacted[2]["content"])

    def test_compact_keeps_medium_data_run_intact_under_24k_tokens(self):
        from team_agent.core.hybrid import RunState, TaskProfile

        prof = TaskProfile.parse("Xử lý tại http://shop.local:8080/ và ghi /app/output/answer.json")
        st = RunState(prof)
        payload = {"rows": [[f"SP-{i}", i * 1000] for i in range(120)], "marker": "KEEP_ME_INTACT"}
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            {"role": "tool", "tool_call_id": "c1", "content": json.dumps({
                "success": True, "data": {"result": payload},
            })},
        ] + [{"role": "assistant", "content": f"step {i}"} for i in range(14)]
        compacted = st.compact(msgs)
        self.assertIn("KEEP_ME_INTACT", compacted[2]["content"])

    def test_compact_does_not_evict_gui_history_due_to_base64_screenshot_size(self):
        from team_agent.core.hybrid import RunState, TaskProfile

        prof = TaskProfile.parse("Mở http://gui.local:8000 và ghi /app/output/answer.json")
        st = RunState(prof)
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            {"role": "assistant", "content": "CRITICAL_RULE_M501_KHO_A_21"},
        ] + [{"role": "assistant", "content": f"step {i}"} for i in range(40)] + [
            {"role": "user", "content": [
                {"type": "text", "text": "Current screen"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + ("A" * 240_000)}},
            ]},
        ]
        compacted = st.compact(msgs)
        self.assertEqual(len(compacted), len(msgs))
        self.assertEqual(compacted[2]["content"], "CRITICAL_RULE_M501_KHO_A_21")

    def test_qa_readback_merges_json_api_ui_response_fields(self):
        import asyncio
        from team_agent.contracts import Request
        from team_agent.qa import handle as qa_handle

        class Ctx:
            sources = {"/app/files/bang_gia.xlsx"}
            copies = {}
            instruction = "Tạo đơn tại http://shop.local:8080/"

            async def exec(self, cmd, timeout_ms):
                return 0, "", ""

            async def readback(self, target, timeout_ms):
                return {
                    "state": "json:/api/v1/orders/DH-40101",
                    "elements": [],
                    "text": json.dumps({"id": "DH-40101", "customerId": "KH-205", "lines": [{"sku": "A", "quantity": 2}]}),
                }

        req = Request(
            version="2.1", call_id="c1", timeout_ms=5000,
            args={"tool": "qa.verify", "artifact": "ui:shop:/api/v1/orders/DH-40101",
                  "mode": "subset", "expected": {"customerId": "KH-205"},
                  "observed": {}, "evidence": ["/app/files/bang_gia.xlsx"], "uncertain": []},
        )
        res = asyncio.run(qa_handle(req, Ctx()))
        self.assertEqual(res.data["verdict"], "PASS", res)

    def test_assistant_record_appends_visual_notes_when_content_is_short_stub(self):
        from team_agent.agent import _assistant_record

        msg = {
            "content": "Recorded Quy chế rules.",
            "reasoning_content": "Điều 1: Ngày xét 19/05/2026, hết hạn -> HET_HIEU_LUC. " + ("chi tiết quy chế " * 15),
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "ui_act", "arguments": "{}"}}],
        }
        kept = _assistant_record(msg, keep_notes=True)
        self.assertIn("Recorded Quy chế rules.", kept["content"])
        self.assertIn("HET_HIEU_LUC", kept["content"])


class D5AutoHardeningTests(unittest.IsolatedAsyncioTestCase):
    def test_worker_allows_json_dumps_and_loads_methods(self):
        import subprocess, sys
        from team_agent.data.worker import WORKER

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "app" / "files").mkdir(parents=True)
            patched = WORKER.replace('_FS_ROOT = Path("/")', f'_FS_ROOT = Path({td!r})')
            payload = json.dumps({
                "version": "2.1",
                "call_id": "t-json-dumps",
                "args": {
                    "tool": "data.run",
                    "engine": "python",
                    "task": "json methods",
                    "inputs": [],
                    "params": {
                        "operation": "transform",
                        "code": (
                            "import json as j\n"
                            "def roundtrip(mod, x):\n"
                            "    return mod.loads(mod.dumps(x))\n"
                            "result = roundtrip(j, {'ok': 1})\n"
                        ),
                    },
                },
            })
            proc = subprocess.run([sys.executable, "-I", "-c", patched, payload], text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertTrue(out["success"], out)
            self.assertEqual(out["data"]["result"]["value"], {"ok": 1})

    async def test_agent_rejects_bogus_qa_verify_artifact_and_lists_observed_targets_on_ui_act(self):
        from types import SimpleNamespace
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = "Mở http://shop.local:8080/quan-ly để duyệt phiếu chi và ghi `/app/output/answer.json`."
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
            resp("r1", calls=[mkc("c1", "ui_observe", {"target": "shop:/quan-ly"})]),
            resp("r2", calls=[mkc("c2", "ui_act", {
                "target": "shop:/quan-ly/phieu-chi/duyet",
                "action": "click", "value": "{}",
                "expected_before": "page:1", "expected_after": "screen_changed", "operation_id": "op1",
            })]),
            resp("r3", calls=[mkc("c3", "data_write", {"path": "/app/output/answer.json", "content": {"ok": True}})]),
            resp("r4", calls=[mkc("c4", "qa_verify", {
                "artifact": "/app/output/output file",
                "expected": {"ok": True}, "observed": {}, "evidence": ["/app/files/a.txt"], "uncertain": [],
            })]),
            resp("r5", content="stopped"),
        ]
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                return responses.pop(0) if responses else resp("r-end", content="stopped")
        class FakeEnv:
            async def exec(self, command, timeout_sec):
                return 0, "", ""
        async def fake_ui(req, ctx):
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "page:1", "elements": [{"id": "a", "role": "link", "text": "x"}]},
                          evidence=["ok"], error=None)
        async def fake_data(req, ctx):
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"path": req.args.path, "verified": True},
                          evidence=["Read back out.pdf; output verified; sha256=deadbeef1234"], error=None)
        async def fake_qa(req, ctx):
            raise AssertionError("qa handler must NOT be called for unwritten bogus artifact")

        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(
                adapter, {"ui": fake_ui, "data": fake_data, "qa": fake_qa}, trajectory=trajectory
            )
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), SimpleNamespace())
            evs = json.loads((Path(td) / "trajectory.json").read_text(encoding="utf-8"))["events"]
            tool_errs = [e["result"]["error"]["message"] for e in evs if e.get("type") == "tool" and not e["result"]["success"]]
            self.assertTrue(any("shop:/quan-ly" in m for m in tool_errs), tool_errs)
            self.assertTrue(any("/app/output/answer.json" in m for m in tool_errs), tool_errs)

    def test_gui_desktop_prompt_mentions_scroll_for_compose_form(self):
        from team_agent.core.hybrid import TaskProfile
        from team_agent.core.prompts import build_system_prompt
        p = build_system_prompt(TaskProfile.parse("Mở hộp thư trên http://gui.local:8000 để trả lời thư."))
        self.assertIn("Soạn thư", p)

    def test_hybrid_complete_accepts_ui_verify_on_same_channel_different_page(self):
        from types import SimpleNamespace
        from team_agent.core.hybrid import RunState, TaskProfile

        instr = "Mở http://mail.local:8080/erp để trả lời thư và ghi `/app/output/answer.json`."
        st = RunState(TaskProfile.parse(instr))
        ok_obs = SimpleNamespace(success=True, data={"state": "s1", "elements": []})
        ok_act = SimpleNamespace(success=True, data={"verified": True})
        ok_qa = SimpleNamespace(success=True, data={"verdict": "PASS", "issues": []})
        st.record("ui.observe", {"target": "mail:/erp?m=thu&id=M-401"}, ok_obs)
        st.record("ui.act", {"target": "mail:/erp?m=thu&id=M-401", "action": "click"}, ok_act)
        st.record("data.write", {"path": "/app/output/answer.json", "content": {"ok": 1}}, ok_act)
        st.record("qa.verify", {"artifact": "/app/output/answer.json", "mode": "exact"}, ok_qa)
        # Verify on inbox/list URL of the SAME mail channel (different query string)
        st.record("qa.verify", {"artifact": "ui:mail:/erp?m=thu", "mode": "subset"}, ok_qa)
        self.assertEqual(st.unverified(), set())
        self.assertTrue(st.complete())

    async def test_two_step_confirmation_accepts_prefix_of_last_post_state(self):
        from team_agent.contracts import Request, check
        from team_agent.ui import handle as ui_handle, _session_for

        class FakeCtx:
            allowed_channels = {"shop"}
            allowed_hosts = {"shop.local"}
            obs_n = 0
            async def exec(self, command, timeout_ms):
                if '"op": "observe"' in command or '"op":"observe"' in command:
                    self.obs_n += 1
                    st = "Phiếu chi PC-2100 · Quản trị Kho" if self.obs_n == 1 else "Đã duyệt PC-2100 · Quản trị Kho"
                    return 0, json.dumps({
                        "state": st, "text": st,
                        "elements": [{"id": "f1", "role": "form", "text": "", "action": "/duyet", "method": "POST"}],
                        "record_id": "/xem?ma=PC-2100",
                    }), ""
                return 0, json.dumps({"ok": True, "evidence": "confirmed", "post_state": "Đã duyệt PC-2100"}), ""

        ctx = FakeCtx()
        sess = _session_for(ctx)
        sess.last_post_state["shop:/xem?ma=PC-2100"] = "Xác nhận thao tác · Quản trị Kho"
        sess.last_post_actions["shop:/xem?ma=PC-2100"] = {"/duyet"}
        req = Request(
            version="2.1", call_id="c-2step", timeout_ms=5000,
            args={
                "tool": "ui.act",
                "target": "shop:/xem?ma=PC-2100",
                "action": "click",
                "value": json.dumps({"path": "/duyet", "method": "POST", "data": {"confirm": "1"}}),
                "expected_before": "Xác nhận thao tác",
                "expected_after": "screen_changed",
                "operation_id": "op-confirm-1",
            },
        )
        res = check(req, await ui_handle(req, ctx))
        self.assertTrue(res.success, res.error)

    def test_profile_guard_lists_allowed_channels_on_wrong_channel(self):
        from team_agent.core.hybrid import TaskProfile
        prof = TaskProfile.parse("Mở http://shop.local:8080/ để xử lý đơn hàng và hộp thư.")
        with self.assertRaises(ValueError) as ctx:
            prof.guard("ui.observe", {"target": "mail:/"})
        self.assertIn("shop", str(ctx.exception))

    def test_mail_post_erp_303_to_erp_with_query_has_safe_readback(self):
        ns = _load_driver()
        orig = ns["_http_req"]
        seen = []
        def fake_req(url, *, method="GET", headers=None, body=None, timeout=10.0):
            seen.append((method, url))
            if method == "POST":
                return 303, "/erp?m=thu&sent=1", b""
            return 200, "text/html", b"<title>Hop thu</title><p>Da gui thu</p>"
        ns["_http_req"] = fake_req
        try:
            with patch.dict(os.environ, {"TEAM_WEB_BASE_URLS": json.dumps({"mail": "http://mail.local:8080"})}):
                res = ns["_handle_web"]({
                    "op": "act",
                    "channel": "mail",
                    "record_id": "/",
                    "action": "click",
                    "value": json.dumps({"path": "/erp", "method": "POST", "data": {"m": "thu", "body": "ok"}}),
                    "allowed_actions": ["/erp"],
                    "allowed_hosts": ["mail.local"],
                }, 5.0)
        finally:
            ns["_http_req"] = orig
        self.assertTrue(res.get("ok"), res)
        self.assertIn("readback", res)
        self.assertEqual(seen, [("POST", "http://mail.local:8080/erp"), ("GET", "http://mail.local:8080/erp?m=thu&sent=1")])

    def test_tool_arguments_parses_stringified_json_params_and_inputs(self):
        from team_agent.agent import _tool_arguments
        raw = json.dumps({
            "engine": "python",
            "task": "parse_mail",
            "inputs": '["/app/files/a.csv"]',
            "params": '{"operation": "transform", "code": "result = 42"}',
        })
        parsed = _tool_arguments("data.run", raw)
        self.assertEqual(parsed["inputs"], ["/app/files/a.csv"])
        self.assertEqual(parsed["params"], {"operation": "transform", "code": "result = 42"})

    def test_worker_read_file_supports_tmp_web_att_and_xml_et_and_hashlib_and_2arg_download(self):
        import subprocess, sys, tempfile
        from team_agent.data.worker import WORKER

        with tempfile.TemporaryDirectory() as td:
            root_d = Path(td)
            (root_d / "app" / "files").mkdir(parents=True)
            (root_d / "tmp").mkdir(parents=True)
            att = root_d / "tmp" / "web_att_deadbeef1234.xml"
            att.write_text("<HDon><SHDon>0000800</SHDon></HDon>", encoding="utf-8")
            csv_att = root_d / "tmp" / "web_att_cafebabe1234.csv"
            csv_att.write_text("sku,qty\nA1,5\n", encoding="utf-8")

            code = (
                "import hashlib\n"
                "import xml.etree.ElementTree as ET\n"
                "xml_txt = read_file('/tmp/web_att_deadbeef1234.xml')\n"
                "root = ET.fromstring(xml_txt)\n"
                "sh = root.findtext('SHDon')\n"
                "csv_data = read_file('/tmp/web_att_cafebabe1234.csv')\n"
                "digest = hashlib.sha256(sh.encode('utf-8')).hexdigest()[:8]\n"
                "result = {'sh': sh, 'rows': csv_data['rows'], 'h': digest}\n"
            )
            payload = {
                "version": "2.1", "call_id": "c-att",
                "args": {"tool": "data.run", "engine": "python", "task": "parse", "inputs": [],
                         "params": {"operation": "transform", "code": code}},
            }
            runner = WORKER.replace('_FS_ROOT = Path("/")', f'_FS_ROOT = Path({str(root_d)!r})')
            proc = subprocess.run([sys.executable, "-c", runner, json.dumps(payload)],
                                  capture_output=True, text=True, check=True)
            out = json.loads(proc.stdout)
            self.assertTrue(out["success"], out)
            val = out["data"]["result"]["value"]
            self.assertEqual(val["sh"], "0000800")
            self.assertEqual(val["rows"], [["A1", "5"]])
            self.assertEqual(len(val["h"]), 8)
            self.assertIn("/tmp/web_att_deadbeef1234.xml", out["data"].get("sources", []))

    async def test_agent_marks_missed_gui_click_and_hints_copy_auto_verified(self):
        from types import SimpleNamespace
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Failure, Result
        from team_agent.core import Core

        instr = "Mở màn hình desktop ảo http://gui.local:8000 để xử lý và sao chép tệp vào `/app/output/out.pdf`."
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
            resp("r2", calls=[mkc("c2", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": "215,400",
                "expected_before": "gui.local|screen:aaa", "expected_after": "screen_changed", "operation_id": "op1",
            })]),
            resp("r3", calls=[mkc("c3", "data_write", {
                "path": "/app/output/out.pdf", "content": {"operation": "copy"}, "source": "/app/ho_so/a.pdf",
            })]),
            resp("r4", content="done"),
        ]
        seen_msgs = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                seen_msgs.append(kwargs["messages"])
                return responses.pop(0) if responses else resp("r-end", content="done")

        exec_cmds = []
        class FakeEnv:
            async def exec(self, command, timeout_sec):
                exec_cmds.append(command)
                import base64
                png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32).decode("ascii")
                return 0, json.dumps({"mime": "image/png", "data": png}), ""

        async def fake_ui(req, ctx):
            if req.args.tool == "ui.observe":
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "gui.local|screen:aaa", "elements": [], "screenshot_path": "/tmp/s1.png"},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=False, data={}, evidence=[],
                          error=Failure(code="VERIFY_FAILED", message="screen unchanged after GUI click (still 'gui.local|screen:aaa')", retryable=True))

        async def fake_data(req, ctx):
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"path": req.args.path, "verified": True},
                          evidence=["Read back out.pdf; output verified; sha256=deadbeef1234"], error=None)

        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(
                adapter, {"ui": fake_ui, "data": fake_data}, trajectory=trajectory
            )
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), SimpleNamespace())
            self.assertTrue(any("mark=215,400" in cmd for cmd in exec_cmds), exec_cmds)
            last_msgs = seen_msgs[-1]
            tool_msgs = [m["content"] for m in last_msgs if m.get("role") == "tool"]
            self.assertTrue(any("deadbeef1234" in c and "qa_verify" in c for c in tool_msgs), tool_msgs)

    def test_web_observe_spa_shell_auto_fetches_same_origin_app_js_apis(self):
        ns = _load_driver()
        orig = ns["_http_req"]
        seen = []
        def fake_req(url, *, method="GET", headers=None, body=None, timeout=10.0):
            seen.append(url)
            if url.endswith("/assets/app.js"):
                js = "fetch('/api/v1/orders', {method:'POST', body: JSON.stringify({})}); fetch('/api/v1/mail/send', {method:'POST'});"
                return 200, "application/javascript", js.encode("utf-8")
            html = "<html><title>Shop SPA</title><body><div id='app'>Loading...</div><script src='/assets/app.js'></script></body></html>"
            return 200, "text/html", html.encode("utf-8")
        ns["_http_req"] = fake_req
        try:
            with patch.dict(os.environ, {"TEAM_WEB_BASE_URLS": json.dumps({"shop": "http://shop.local:8080"})}):
                res = ns["_handle_web"]({
                    "op": "observe", "channel": "shop", "record_id": "/",
                    "allowed_hosts": ["shop.local"],
                }, 5.0)
        finally:
            ns["_http_req"] = orig
        self.assertIn("/api/v1/orders", res.get("text", ""))
        self.assertIn("/api/v1/mail/send", res.get("text", ""))
        self.assertEqual(seen, ["http://shop.local:8080/", "http://shop.local:8080/assets/app.js"])

    async def test_agent_marks_successful_gui_click_with_crosshair_and_pixel_hint(self):
        from types import SimpleNamespace
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = "Mở màn hình desktop ảo http://gui.local:8000 để xử lý."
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
            resp("r2", calls=[mkc("c2", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": "215,380",
                "expected_before": "gui.local|screen:aaa", "expected_after": "screen_changed", "operation_id": "op1",
            })]),
            resp("r3", content="done"),
        ]
        seen_msgs = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                seen_msgs.append(kwargs["messages"])
                return responses.pop(0) if responses else resp("r-end", content="done")

        exec_cmds = []
        class FakeEnv:
            async def exec(self, command, timeout_sec):
                exec_cmds.append(command)
                import base64
                png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32).decode("ascii")
                return 0, json.dumps({"mime": "image/png", "data": png, "w": 1280, "h": 800}), ""

        async def fake_ui(req, ctx):
            if req.args.tool == "ui.observe":
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "gui.local|screen:aaa", "elements": [], "screenshot_path": "/tmp/s1.png"},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "screen_changed", "operation_id": req.args.operation_id, "page_state": "gui.local|screen:bbb", "verified": True, "screenshot_path": "/tmp/s2.png"},
                          evidence=["ok"], error=None)

        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(
                adapter, {"ui": fake_ui}, trajectory=trajectory
            )
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), SimpleNamespace())
            self.assertTrue(any("mark=215,380" in cmd for cmd in exec_cmds), exec_cmds)
            img_msg = next(m for m in seen_msgs[-1] if isinstance(m.get("content"), list))
            self.assertIn("1280x800", img_msg["content"][0]["text"])
            self.assertIn("0..1000", img_msg["content"][0]["text"])

    def test_gui_local_key_sequence_supports_type_prefix_for_ctrl_f_navigation(self):
        ns = _load_driver()
        orig = ns["_http_req"]
        sent = []
        def fake_req(url, *, method="GET", headers=None, body=None, timeout=10.0):
            if body:
                sent.append(json.loads(body.decode("utf-8")))
            return 200, "application/json", b'{"ok":true}'
        ns["_http_req"] = fake_req
        try:
            with tempfile.TemporaryDirectory() as td:
                tf = Path(td) / "tok"
                tf.write_text("secret-tok", encoding="utf-8")
                with patch.dict(os.environ, {"TEAM_GUI_BASE_URL": "http://gui.local:8000", "TEAM_GUI_TOKEN_FILE": str(tf)}):
                    res = ns["_handle_gui_local"]({
                        "op": "act",
                        "channel": "gui.local",
                        "action": "key",
                        "value": json.dumps({"sequence": ["ctrl+f", "ctrl+a", "backspace", "type:M-501", "escape", "return"]}),
                        "allowed_hosts": ["gui.local"],
                    }, 5.0)
        finally:
            ns["_http_req"] = orig
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(len(sent), 6)
        self.assertEqual(sent[0], {"type": "key", "keys": ["ctrl", "f"]})
        self.assertEqual(sent[3], {"type": "type", "text": "M-501"})
        self.assertEqual(sent[4], {"type": "key", "keys": ["escape"]})
        self.assertEqual(sent[5], {"type": "key", "keys": ["return"]})

    async def test_agent_returns_pass_if_closing_turn_hits_429_after_all_verified(self):
        from types import SimpleNamespace
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        class RateLimitError(Exception):
            pass

        instr = "Ghi `/app/output/answer.json`."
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
            resp("r1", calls=[mkc("c1", "data_write", {"path": "/app/output/answer.json", "content": {"ok": 1}})]),
            resp("r2", calls=[mkc("c2", "qa_verify", {
                "artifact": "/app/output/answer.json", "expected": {"ok": 1}, "observed": {"ok": 1},
                "evidence": ["/app/files/in.txt"], "uncertain": [],
            })]),
        ]
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                if responses:
                    return responses.pop(0)
                raise RateLimitError("429 on closing prose turn")
        class FakeEnv:
            async def exec(self, command, timeout_sec):
                return 0, "", ""
        async def fake_data(req, ctx):
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"path": req.args.path, "verified": True}, evidence=["ok"], error=None)
        async def fake_qa(req, ctx):
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"verdict": "PASS", "issues": []}, evidence=["ok"], error=None)

        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(
                adapter, {"data": fake_data, "qa": fake_qa}, trajectory=trajectory
            )
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False), \
                    patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
                status = await agent.run(instr, FakeEnv(), SimpleNamespace())
            self.assertEqual(status, "PASS")

    async def test_agent_blocks_repeated_identical_gui_click_on_same_screen_and_warns_on_revisit_loop(self):
        from types import SimpleNamespace
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = "Mở màn hình desktop ảo http://gui.local:8000 để xử lý."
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
            resp("r2", calls=[mkc("c2", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": "30,265",
                "expected_before": "gui.local|screen:inbox1", "expected_after": "screen_changed", "operation_id": "op1",
            })]),
            # Go back to inbox1 via Ctrl+F
            resp("r3", calls=[mkc("c3", "ui_act", {
                "target": "gui.local:desktop", "action": "key", "value": '{"sequence":["ctrl+f","type:Hộp thư","escape","return"]}',
                "expected_before": "gui.local|screen:mail602", "expected_after": "screen_changed", "operation_id": "op2",
            })]),
            # 2nd click on a previously working nav link (30,265) on inbox1 is allowed (legitimate return)
            resp("r4", calls=[mkc("c4", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": "30,265",
                "expected_before": "gui.local|screen:inbox1", "expected_after": "screen_changed", "operation_id": "op3",
            })]),
            # Go back to inbox1 again
            resp("r4b", calls=[mkc("c4b", "ui_act", {
                "target": "gui.local:desktop", "action": "key", "value": '{"sequence":["alt+left"]}',
                "expected_before": "gui.local|screen:mail602", "expected_after": "screen_changed", "operation_id": "op3b",
            })]),
            # 3rd click on the EXACT same spot (30,265) on inbox1 -> MUST be blocked pre-exec!
            resp("r4c", calls=[mkc("c4c", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": "30,265",
                "expected_before": "gui.local|screen:inbox1", "expected_after": "screen_changed", "operation_id": "op4",
            })]),
            resp("r5", content="done"),
        ]
        seen_msgs = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                seen_msgs.append(kwargs["messages"])
                return responses.pop(0) if responses else resp("r-end", content="done")

        class FakeEnv:
            async def exec(self, command, timeout_sec):
                import base64
                png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32).decode("ascii")
                return 0, json.dumps({"mime": "image/png", "data": png, "w": 1280, "h": 800}), ""

        ui_calls = []
        async def fake_ui(req, ctx):
            ui_calls.append(req.args.operation_id if hasattr(req.args, "operation_id") else "obs")
            if req.args.tool == "ui.observe":
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "gui.local|screen:inbox1", "elements": [], "screenshot_path": "/tmp/s1.png"},
                              evidence=["ok"], error=None)
            st = "gui.local|screen:mail602" if req.args.operation_id in ("op1", "op3") else "gui.local|screen:inbox1"
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "screen_changed", "operation_id": req.args.operation_id, "page_state": st, "verified": True, "screenshot_path": "/tmp/s2.png"},
                          evidence=["ok"], error=None)

        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(
                adapter, {"ui": fake_ui}, trajectory=trajectory
            )
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), SimpleNamespace())
            self.assertIn("op3", ui_calls)
            self.assertNotIn("op4", ui_calls)
            tool_msgs = [m["content"] for m in seen_msgs[-1] if m.get("role") == "tool"]
            self.assertTrue(any("ctrl+f" in c.lower() and "already clicked" in c.lower() for c in tool_msgs), tool_msgs)

    def test_web_act_rejects_gui_pixel_clicks_and_fields_macros(self):
        ns = _load_driver()
        with patch.dict(os.environ, {"TEAM_WEB_BASE_URLS": json.dumps({"shop": "http://shop.local:8080"})}):
            r1 = ns["_handle_web"]({
                "op": "act", "channel": "shop", "record_id": "/admin", "action": "click",
                "value": '{"clicks":[[430,142]]}', "allowed_hosts": ["shop.local"],
            }, 5.0)
            r2 = ns["_handle_web"]({
                "op": "act", "channel": "shop", "record_id": "/admin", "action": "type",
                "value": '{"fields":[{"x":100,"y":200,"text":"hi"}]}', "allowed_hosts": ["shop.local"],
            }, 5.0)
        self.assertIn("error", r1)
        self.assertEqual(r1["error"]["code"], "INVALID_INPUT")
        self.assertIn("gui.local", r1["error"]["message"])
        self.assertIn("error", r2)
        self.assertEqual(r2["error"]["code"], "INVALID_INPUT")

    async def test_doc_extract_batch_supports_up_to_32_files_and_hints_csv_to_read_file(self):
        from team_agent.contracts import Request
        from team_agent.doc import handle as doc_handle

        class FakeCtx:
            async def exec(self, cmd, timeout_ms):
                return 0, json.dumps({"pages": [[1, "hello", False]], "count": 1}), ""
            async def infer(self, prompt, images, timeout_ms):
                return "ok"

        # 1. CSV rejected with helpful read_file hint
        req_csv = Request(version="2.1", call_id="c-csv", timeout_ms=5000, args={
            "tool": "doc.extract", "path": "/tmp/web_att_abc.csv", "fields": ["text"],
        })
        res_csv = await doc_handle(req_csv, FakeCtx())
        self.assertFalse(res_csv.success)
        self.assertIn("read_file", res_csv.error.message)

        # 2. 24-file batch succeeds (>12 old cap, <=32 new cap)
        req_24 = Request(version="2.1", call_id="c-24", timeout_ms=10000, args={
            "tool": "doc.extract",
            "path": "/app/ho_so/f01.pdf",
            "extra_paths": [f"/app/ho_so/f{i:02d}.pdf" for i in range(2, 25)],
            "fields": ["text"],
        })
        res_24 = await doc_handle(req_24, FakeCtx())
        self.assertTrue(res_24.success, res_24.error)
        self.assertIn("f24.pdf", res_24.data["values"]["text"])

    def test_worker_prepopulates_json_re_base64_and_hints_session_and_csv_dict(self):
        import subprocess, sys, tempfile
        from team_agent.data.worker import WORKER

        with tempfile.TemporaryDirectory() as td:
            root_d = Path(td)
            (root_d / "app" / "files").mkdir(parents=True)
            (root_d / "app" / "files" / "a.csv").write_text("k,v\n1,2\n", encoding="utf-8")
            runner = WORKER.replace('_FS_ROOT = Path("/")', f'_FS_ROOT = Path({str(root_d)!r})')

            # 1. Pre-populated json & re without import + base64 import
            code1 = "import base64\nresult = {'j': json.loads('{\"x\":1}'), 'm': re.findall(r'\\d+', 'a12b'), 'b': base64.b64decode('aGk=').decode('utf-8')}"
            p1 = {"version": "2.1", "call_id": "c1", "args": {"tool": "data.run", "engine": "python", "task": "t", "inputs": [], "params": {"operation": "transform", "code": code1}}}
            out1 = json.loads(subprocess.run([sys.executable, "-c", runner, json.dumps(p1)], capture_output=True, text=True, check=True).stdout)
            self.assertTrue(out1["success"], out1)
            self.assertEqual(out1["data"]["result"]["value"], {"j": {"x": 1}, "m": ["12"], "b": "hi"})

            # 2. Reading /app/.session explains auto-injection
            p2 = {"version": "2.1", "call_id": "c2", "args": {"tool": "data.inspect", "path": "/app/.session"}}
            out2 = json.loads(subprocess.run([sys.executable, "-c", runner, json.dumps(p2)], capture_output=True, text=True, check=True).stdout)
            self.assertFalse(out2["success"])
            self.assertIn("auto-injected", out2["error"]["message"])

            # 3. Calling .split() on CSV dict gives clear dict-shape hint
            code3 = "d = read_file('/app/files/a.csv')\nresult = d.split('\\n')"
            p3 = {"version": "2.1", "call_id": "c3", "args": {"tool": "data.run", "engine": "python", "task": "t", "inputs": [], "params": {"operation": "transform", "code": code3}}}
            out3 = json.loads(subprocess.run([sys.executable, "-c", runner, json.dumps(p3)], capture_output=True, text=True, check=True).stdout)
            self.assertFalse(out3["success"])
            self.assertIn("rows", out3["error"]["message"])

    async def test_agent_blocks_repeated_missed_gui_click_and_repeated_ctrl_f_on_same_screen(self):
        from types import SimpleNamespace
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Failure, Result
        from team_agent.core import Core

        instr = "Mở màn hình desktop ảo http://gui.local:8000 để xử lý."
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
            # Missed click 1 at (200,40) -> screen unchanged
            resp("r2", calls=[mkc("c2", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": "200,40",
                "expected_before": "gui.local|screen:s1", "expected_after": "screen_changed", "operation_id": "op1",
            })]),
            # Repeat missed click at (200,40) on same screen -> MUST be blocked pre-exec!
            resp("r3", calls=[mkc("c3", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": "200,40",
                "expected_before": "gui.local|screen:s1", "expected_after": "screen_changed", "operation_id": "op2",
            })]),
            # Ctrl+F attempt 1 on s1 -> screen unchanged
            resp("r4", calls=[mkc("c4", "ui_act", {
                "target": "gui.local:desktop", "action": "key",
                "value": '{"sequence":["ctrl+f","ctrl+a","backspace","type:M-502","escape","return"]}',
                "expected_before": "gui.local|screen:s1", "expected_after": "screen_changed", "operation_id": "op3",
            })]),
            # Repeat same Ctrl+F on same screen s1 -> MUST be blocked pre-exec!
            resp("r5", calls=[mkc("c5", "ui_act", {
                "target": "gui.local:desktop", "action": "key",
                "value": '{"sequence":["ctrl+f","ctrl+a","backspace","type:M-502","escape","return"]}',
                "expected_before": "gui.local|screen:s1", "expected_after": "screen_changed", "operation_id": "op4",
            })]),
            resp("r6", content="done"),
        ]
        seen_msgs = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                seen_msgs.append(kwargs["messages"])
                return responses.pop(0) if responses else resp("r-end", content="done")

        class FakeEnv:
            async def exec(self, command, timeout_sec):
                import base64
                png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32).decode("ascii")
                return 0, json.dumps({"mime": "image/png", "data": png, "w": 1280, "h": 800}), ""

        ui_ops = []
        async def fake_ui(req, ctx):
            ui_ops.append(req.args.operation_id if hasattr(req.args, "operation_id") else "obs")
            if req.args.tool == "ui.observe":
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "gui.local|screen:s1", "elements": [], "screenshot_path": "/tmp/s1.png"},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=False, data={}, evidence=[],
                          error=Failure(code="VERIFY_FAILED", message="screen unchanged after GUI click (still 'gui.local|screen:s1')", retryable=True))

        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(
                adapter, {"ui": fake_ui}, trajectory=trajectory
            )
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), SimpleNamespace())
            self.assertNotIn("op2", ui_ops)
            self.assertNotIn("op4", ui_ops)

    def test_prompts_zero_public_field_overfit_and_pure_gui_blocks_blind_doc_extract(self):
        from team_agent.core.hybrid import TaskProfile
        from team_agent.core.prompts import build_system_prompt

        p_gui = TaskProfile.parse("Mở hộp thư trên Chromium tại http://gui.local:8000 để xử lý và ghi `/app/output/answer.json`.")
        prompt = build_system_prompt(p_gui)
        for leaked in ("het_han", "gia_lech", "khong_nhan", "hoa_don_lech"):
            self.assertNotIn(leaked, prompt)
        with self.assertRaises(ValueError):
            p_gui.guard("doc.extract", {"path": "/app/files/IMG_0001.png", "fields": ["text"]})
        # A gui.local task that DOES reference /app/files/ must still allow doc.extract
        p_mixed = TaskProfile.parse("Đọc `/app/files/policy.pdf` rồi nhập vào http://gui.local:8000.")
        p_mixed.guard("doc.extract", {"path": "/app/files/policy.pdf", "fields": ["text"]})

    def test_web_act_rejects_list_json_body_and_gui_3plus_fields_requires_visual_check_before_submit(self):
        ns = _load_driver()
        with patch.dict(os.environ, {"TEAM_WEB_BASE_URLS": json.dumps({"shop": "http://shop.local:8080"})}):
            r_list = ns["_handle_web"]({
                "op": "act", "channel": "shop", "record_id": "/", "action": "click",
                "value": json.dumps({"path": "/api/v1/orders/DH-1/lines", "method": "POST", "json": [{"sku": "A"}]}),
                "allowed_hosts": ["shop.local"],
            }, 5.0)
        self.assertIn("error", r_list)
        self.assertEqual(r_list["error"]["code"], "INVALID_INPUT")
        self.assertIn("requests", r_list["error"]["message"])

        with tempfile.TemporaryDirectory() as td:
            tf = Path(td) / "tok"
            tf.write_text("tok", encoding="utf-8")
            with patch.dict(os.environ, {"TEAM_GUI_BASE_URL": "http://gui.local:8000", "TEAM_GUI_TOKEN_FILE": str(tf)}):
                r_gui = ns["_handle_gui_local"]({
                    "op": "act", "channel": "gui.local", "action": "type",
                    "value": json.dumps({
                        "fields": [
                            {"x": 100, "y": 500, "text": "a@b.vn"},
                            {"x": 200, "y": 500, "text": "Subject"},
                            {"x": 300, "y": 500, "text": "M-1"},
                        ],
                        "submit": {"x": 500, "y": 600},
                    }),
                    "allowed_hosts": ["gui.local"],
                }, 5.0)
        self.assertIn("error", r_gui)
        self.assertEqual(r_gui["error"]["code"], "INVALID_INPUT")
        self.assertIn("visually", r_gui["error"]["message"].lower())

    def test_worker_re_helpers_accept_optional_flags_arg(self):
        import subprocess, sys, tempfile
        from team_agent.data.worker import WORKER

        with tempfile.TemporaryDirectory() as td:
            root_d = Path(td)
            (root_d / "app" / "files").mkdir(parents=True)
            code = "result = {'f': re_findall('abc', 'ABC abc', re.I), 's': re_sub('a', 'x', 'AbA', re.I), 'm': bool(re_search('hello', 'HELLO', re.I))}"
            p = {"version": "2.1", "call_id": "c-re", "args": {"tool": "data.run", "engine": "python", "task": "t", "inputs": [], "params": {"operation": "transform", "code": code}}}
            runner = WORKER.replace('_FS_ROOT = Path("/")', f'_FS_ROOT = Path({str(root_d)!r})')
            out = json.loads(subprocess.run([sys.executable, "-c", runner, json.dumps(p)], capture_output=True, text=True, check=True).stdout)
            self.assertTrue(out["success"], out)
            self.assertEqual(out["data"]["result"]["value"], {"f": ["ABC", "abc"], "s": "xbx", "m": True})

    def test_gui_local_rejects_typing_screenshot_api_url_into_browser(self):
        ns = _load_driver()
        with tempfile.TemporaryDirectory() as td:
            tf = Path(td) / "tok"
            tf.write_text("tok", encoding="utf-8")
            with patch.dict(os.environ, {"TEAM_GUI_BASE_URL": "http://gui.local:8000", "TEAM_GUI_TOKEN_FILE": str(tf)}):
                res = ns["_handle_gui_local"]({
                    "op": "act", "channel": "gui.local", "action": "key",
                    "value": json.dumps({"sequence": ["ctrl+l", "type:gui.local:8000", "enter"]}),
                    "allowed_hosts": ["gui.local"],
                }, 5.0)
        self.assertIn("error", res)
        self.assertEqual(res["error"]["code"], "INVALID_INPUT")

    def test_image_script_uses_edge_only_labels_and_png_450kb_444_fallback(self):
        from team_agent.core.harbor_adapter import _IMAGE_SCRIPT

        self.assertNotIn("h//2", _IMAGE_SCRIPT)
        self.assertNotIn("w//2", _IMAGE_SCRIPT)
        self.assertIn("rgba(255,0,0,0.15)", _IMAGE_SCRIPT)
        self.assertIn("rgba(0,80,255,0.07)", _IMAGE_SCRIPT)
        self.assertIn("blue_txt", _IMAGE_SCRIPT)
        self.assertIn("'png:-'", _IMAGE_SCRIPT)
        self.assertIn("460800", _IMAGE_SCRIPT)
        self.assertIn("'-sampling-factor','4:4:4'", _IMAGE_SCRIPT)
        self.assertIn("'-quality','95'", _IMAGE_SCRIPT)

    def test_compact_trims_old_data_run_tool_call_arguments_immutably_and_pins_6000_doc(self):
        import copy
        from team_agent.core.hybrid import RunState, TaskProfile

        prof = TaskProfile.parse("Xử lý tại http://shop.local:8080/ và ghi /app/output/answer.json")
        st = RunState(prof)
        big_code = "rows = [" + ",".join(f"{i}" for i in range(1500)) + "]\nresult = {'n': len(rows)}"
        big_args = json.dumps({
            "engine": "python", "task": "compute big table",
            "inputs": ["/app/files/a.csv"],
            "params": {"operation": "transform", "code": big_code},
        })
        self.assertGreater(len(big_args), 4000)
        doc_text = "START_RULE " + ("d" * 4800) + " RULE_TAIL_5000"
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            {"role": "tool", "tool_call_id": "c-doc", "content": json.dumps({"success": True, "data": {"values": {"text": doc_text}}})},
            {"role": "assistant", "content": "running script", "tool_calls": [
                {"id": "c-run", "type": "function", "function": {"name": "data_run", "arguments": big_args}}
            ]},
            {"role": "tool", "tool_call_id": "c-run", "content": json.dumps({"success": True, "data": {"result": {"n": 1500}}})},
        ] + [
            {"role": "assistant", "content": "x" * 1800} for _ in range(25)
        ]
        snapshot = copy.deepcopy(msgs)
        c1 = st.compact(msgs)
        # Immutability: input msgs untouched
        self.assertEqual(msgs, snapshot)
        # Old data_run arguments trimmed to valid compact JSON and idempotent
        trimmed_tc = c1[3]["tool_calls"][0]["function"]["arguments"]
        self.assertLess(len(trimmed_tc), 600)
        parsed = json.loads(trimmed_tc)
        self.assertEqual(parsed["engine"], "python")
        self.assertEqual(parsed["inputs"], ["/app/files/a.csv"])
        self.assertIn("compacted", parsed["params"]["code"])
        c2 = st.compact(c1)
        self.assertEqual(c2[3]["tool_calls"][0]["function"]["arguments"], trimmed_tc)

        # Hard-trim (>35K tokens) preserves up to 6000 chars of [doc]
        huge_msgs = msgs + [{"role": "assistant", "content": "z" * 4000} for _ in range(30)]
        hc = st.compact(huge_msgs)
        self.assertIn("RULE_TAIL_5000", hc[2]["content"])

    def test_prompts_no_pdf_zoom_out_and_requires_pre_mutation_verification(self):
        from team_agent.core.hybrid import TaskProfile
        from team_agent.core.prompts import build_system_prompt

        p_gui = TaskProfile.parse("Mở hộp thư trên Chromium tại http://gui.local:8000 để xử lý và ghi `/app/output/answer.json`.")
        pg = build_system_prompt(p_gui)
        self.assertNotIn("Zoom PDFs out", pg)
        self.assertIn('NEVER press "ctrl+-"', pg)
        self.assertIn("irreversible", pg.lower())

        p_web = TaskProfile.parse("Duyệt phiếu chi tại http://shop.local:8080/quan-ly và ghi `/app/output/answer.json`.")
        pw = build_system_prompt(p_web)
        self.assertIn("SAME observed page target", pw)
        self.assertIn("irreversible", pw.lower())

    def test_driver_web_act_html_form_error_explains_detail_page_vs_final_state(self):
        ns = _load_driver()
        with patch.dict(os.environ, {"TEAM_WEB_BASE_URLS": json.dumps({"shop": "http://shop.local:8080"})}):
            res = ns["_handle_web"]({
                "op": "act", "channel": "shop", "record_id": "/quan-ly/phieu-chi/xem?ma=PC-1",
                "action": "click",
                "value": json.dumps({"path": "/quan-ly/phieu-chi/duyet", "method": "POST", "data": {"ma": "PC-1"}}),
                "allowed_hosts": ["shop.local"],
                "allowed_actions": [],
            }, 5.0)
        self.assertIn("error", res)
        msg = res["error"]["message"]
        self.assertIn("detail page", msg)
        self.assertIn("final state", msg)

    async def test_agent_observe_error_lists_recent_targets_and_emits_batch_hint_after_3_web_gets(self):
        from types import SimpleNamespace
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = "Mở http://shop.local:8080/quan-ly để duyệt phiếu chi và ghi `/app/output/answer.json`."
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

        obs_targets = [f"shop:/quan-ly/chung-tu-kho/xem?ma=NK-{i:04d}" for i in range(1, 10)] + [
            "shop:/quan-ly/phieu-chi/xem?ma=PC-99"
        ]
        responses = [
            resp(f"r{i}", calls=[mkc(f"c{i}", "ui_observe", {"target": t})])
            for i, t in enumerate(obs_targets, 1)
        ] + [
            resp("r-act", calls=[mkc("c-act", "ui_act", {
                "target": "shop:/quan-ly/phieu-chi/duyet",
                "action": "click", "value": "{}",
                "expected_before": "page:1", "expected_after": "screen_changed", "operation_id": "op1",
            })]),
            resp("r-end", content="done"),
        ]
        class FakeGW:
            def __init__(self):
                self.seen_messages = []
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                self.seen_messages.append(kwargs["messages"])
                return responses.pop(0) if responses else resp("r-stop", content="done")
        class FakeEnv:
            async def exec(self, command, timeout_sec):
                return 0, "", ""
        async def fake_ui(req, ctx):
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "page:1", "elements": [{"id": "a", "role": "link", "text": "x"}]},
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
            self.assertTrue(any("PC-99" in m and "HTML forms" in m for m in tool_errs), tool_errs)
            last_msgs = gw.seen_messages[-1]
            tool_payloads = [m["content"] for m in last_msgs if m.get("role") == "tool"]
            self.assertTrue(any("batch_hint" in tp and "web_get" in tp for tp in tool_payloads), tool_payloads[-3:])

    async def test_gui_local_blocks_window_close_x_and_guards_taskbar_clicks(self):
        from types import SimpleNamespace
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = "Mở hộp thư trên Chromium tại http://gui.local:8000 để xử lý và ghi `/app/output/answer.json`."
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
            # 1) Top-right window close X must be hard-blocked
            resp("r2", calls=[mkc("c2", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": "1260,18",
                "expected_before": "gui.local|screen:aaa", "expected_after": "screen_changed", "operation_id": "op1",
            })]),
            # 2) First taskbar click (y>=685) on screen:aaa must be blocked with warning
            resp("r3", calls=[mkc("c3", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": "460,708",
                "expected_before": "gui.local|screen:aaa", "expected_after": "screen_changed", "operation_id": "op2",
            })]),
            # 3) Emergency retry on same blank screen:aaa allowed (#1)
            resp("r4", calls=[mkc("c4", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": "50,702",
                "expected_before": "gui.local|screen:aaa", "expected_after": "screen_changed", "operation_id": "op3",
            })]),
            # 4) Emergency retry #2 on screen:aaa allowed (#2)
            resp("r5", calls=[mkc("c5", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": "80,702",
                "expected_before": "gui.local|screen:aaa", "expected_after": "screen_changed", "operation_id": "op4",
            })]),
            # 5) Third taskbar click must be blocked by cap=2
            resp("r6", calls=[mkc("c6", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": "120,702",
                "expected_before": "gui.local|screen:aaa", "expected_after": "screen_changed", "operation_id": "op5",
            })]),
            resp("r7", content="done"),
        ]
        executed_clicks = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                return responses.pop(0) if responses else resp("r-stop", content="done")
        class FakeEnv:
            async def exec(self, command, timeout_sec):
                return 0, "", ""
        async def fake_ui(req, ctx):
            if req.args.tool == "ui.act":
                executed_clicks.append(req.args.value)
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "screen_changed", "page_state": "gui.local|screen:aaa",
                                    "operation_id": req.args.operation_id, "verified": True},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "gui.local|screen:aaa", "page_state": "gui.local|screen:aaa", "elements": []},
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
            self.assertTrue(any("window close (X)" in m for m in tool_errs), tool_errs)
            self.assertEqual(sum("OS taskbar" in m for m in tool_errs), 2, tool_errs)
            self.assertEqual(executed_clicks, ["50,702", "80,702"])

    async def test_harbor_adapter_retries_http_502_504_status_codes(self):
        from types import SimpleNamespace
        from team_agent.core.budget import TokenBudget
        from team_agent.core.harbor_adapter import HarborAdapter
        from team_agent.core.trajectory import Trajectory

        class FakeGateway502(Exception):
            status_code = 502

        calls = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                calls.append(kwargs["model"])
                if len(calls) == 1:
                    raise FakeGateway502("502 Bad Gateway")
                return SimpleNamespace(
                    id="ok1", model=kwargs["model"],
                    usage=SimpleNamespace(total_tokens=10),
                    choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="ok", tool_calls=[]))],
                )
        class FakeEnv:
            async def exec(self, command, timeout_sec):
                return 0, "", ""

        with tempfile.TemporaryDirectory() as td:
            traj = Trajectory(Path(td) / "t.json")
            adapter = HarborAdapter(FakeEnv(), FakeGW(), "m-primary", deadline=10**12, budget=TokenBudget(10000), trajectory=traj)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "m-primary,m-fallback"}, clear=False),                  patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
                r = await adapter.complete([{"role": "user", "content": "hi"}], 100)
            self.assertEqual(r.id, "ok1")
            self.assertEqual(calls, ["m-primary", "m-fallback"])

    def test_profile_rejects_string_for_instruction_json_array_key(self):
        from team_agent.core.hybrid import TaskProfile

        instr = (
            "Ghi `/app/output/answer.json`:\n```json\n"
            '{"items": ["A"], "optional_list": ["B"] | null, "code": "OK"}\n```'
        )
        prof = TaskProfile.parse(instr)
        # Valid list passes
        prof.guard("data.write", {"path": "/app/output/answer.json", "content": {"items": [], "optional_list": None, "code": "OK"}})
        # String instead of array is rejected generically
        with self.assertRaises(ValueError):
            prof.guard("data.write", {"path": "/app/output/answer.json", "content": {"items": "Không", "optional_list": [], "code": "OK"}})
        # Null for non-nullable array key is rejected
        with self.assertRaises(ValueError):
            prof.guard("data.write", {"path": "/app/output/answer.json", "content": {"items": None, "optional_list": [], "code": "OK"}})

    def test_grid_alpha_softened_and_prompt_copies_sender_from_opened_email(self):
        from team_agent.core.harbor_adapter import _IMAGE_SCRIPT
        from team_agent.core.hybrid import TaskProfile
        from team_agent.core.prompts import build_system_prompt

        self.assertIn("rgba(255,0,0,0.15)", _IMAGE_SCRIPT)
        self.assertIn("rgba(0,80,255,0.07)", _IMAGE_SCRIPT)
        p_gui = TaskProfile.parse("Mở hộp thư trên Chromium tại http://gui.local:8000 để trả lời và ghi `/app/output/answer.json`.")
        prompt = build_system_prompt(p_gui)
        self.assertIn("From/Người gửi", prompt)

    async def test_agent_warns_once_before_ctrl_w_on_gui_local_screen(self):
        from types import SimpleNamespace
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = "Mở hộp thư trên Chromium tại http://gui.local:8000."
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
            resp("r2", calls=[mkc("c2", "ui_act", {
                "target": "gui.local:desktop", "action": "key", "value": "ctrl+w",
                "expected_before": "gui.local|screen:abc", "expected_after": "screen_changed", "operation_id": "op1",
            })]),
            resp("r3", calls=[mkc("c3", "ui_act", {
                "target": "gui.local:desktop", "action": "key", "value": json.dumps({"sequence": ["ctrl+w"]}),
                "expected_before": "gui.local|screen:abc", "expected_after": "screen_changed", "operation_id": "op2",
            })]),
            resp("r4", content="done"),
        ]
        dispatched = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                return responses.pop(0) if responses else resp("r-stop", content="done")
        class FakeEnv:
            async def exec(self, command, timeout_sec):
                return 0, "", ""
        async def fake_ui(req, ctx):
            if req.args.tool == "ui.act":
                dispatched.append(req.args.operation_id)
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "screen_changed", "operation_id": req.args.operation_id, "verified": True},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "gui.local|screen:abc", "elements": [{"id": "d", "role": "window", "text": "x"}]},
                          evidence=["ok"], error=None)

        with tempfile.TemporaryDirectory() as td:
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: FakeGW()
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(
                adapter, {"ui": fake_ui}, trajectory=trajectory
            )
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), SimpleNamespace())
            self.assertEqual(dispatched, [])

    async def test_agent_blocks_gui_ping_pong_click_loop_across_changing_screen_hashes(self):
        from types import SimpleNamespace
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = "Mở hộp thư trên Chromium tại http://gui.local:8000."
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

        # Alternating (411,416) <-> (100,22) with a brand-new screen hash every turn (like opening extra PDF tabs)
        clicks = [("411,416", "s0"), ("100,122", "s1"), ("412,415", "s2"), ("99,123", "s3"), ("411,416", "s4")]
        responses = [resp("r0", calls=[mkc("c0", "ui_observe", {"target": "gui.local:desktop"})])] + [
            resp(f"r{i}", calls=[mkc(f"c{i}", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": xy,
                "expected_before": f"gui.local|screen:{sh}", "expected_after": "screen_changed", "operation_id": f"op{i}",
            })])
            for i, (xy, sh) in enumerate(clicks, 1)
        ] + [resp("r-end", content="done")]

        dispatched = []
        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                return responses.pop(0) if responses else resp("r-stop", content="done")
        class FakeEnv:
            async def exec(self, command, timeout_sec):
                return 0, "", ""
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
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(
                adapter, {"ui": fake_ui}, trajectory=trajectory
            )
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), SimpleNamespace())
            self.assertEqual(dispatched, ["op1", "op2", "op3", "op4"])
            evs = json.loads((Path(td) / "trajectory.json").read_text(encoding="utf-8"))["events"]
            errs = [e["result"]["error"]["message"] for e in evs if e.get("type") == "tool" and not e["result"]["success"]]
            self.assertTrue(any("PING-PONG LOOP" in m for m in errs), errs)

    async def test_agent_emits_spa_hint_when_data_run_fetches_app_js_without_ui_observe(self):
        from types import SimpleNamespace
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = "Xử lý đơn hàng tại http://shop.local:8080/ và ghi `/app/output/answer.json`."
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
            resp("r1", calls=[mkc("c1", "data_run", {
                "engine": "python", "task": "read app.js", "inputs": [],
                "params": {"operation": "transform", "code": "js = web_get('http://shop.local:8080/assets/app.js')\nresult = {'len': len(js)}"},
            })]),
            resp("r2", content="done"),
        ]
        class FakeGW:
            def __init__(self):
                self.seen = []
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                self.seen.append(kwargs["messages"])
                return responses.pop(0) if responses else resp("r-stop", content="done")
        class FakeEnv:
            async def exec(self, command, timeout_sec):
                return 0, "", ""
        async def fake_data(req, ctx):
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"result": {"value": {"len": 5000}}}, evidence=["ok"], error=None)

        with tempfile.TemporaryDirectory() as td:
            gw = FakeGW()
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: gw
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(
                adapter, {"data": fake_data}, trajectory=trajectory
            )
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), SimpleNamespace())
            tool_msgs = [m["content"] for m in gw.seen[-1] if m.get("role") == "tool"]
            self.assertTrue(any("spa_hint" in m and "shop:/assets/app.js" in m for m in tool_msgs), tool_msgs)

    def test_compact_preserves_gui_assistant_notes_up_to_1200_chars(self):
        from team_agent.core.hybrid import RunState, TaskProfile

        prof = TaskProfile.parse("Mở hộp thư trên Chromium tại http://gui.local:8000 để xử lý và ghi `/app/output/answer.json`.")
        st = RunState(prof)
        gui_note = ("Rule note: " + "x" * 650) + " CRITICAL_TAIL_DIEU_4_PER_WAREHOUSE"
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            {"role": "assistant", "content": gui_note, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "ui_act", "arguments": "{}"}}
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"success": True, "data": {"state": "screen_changed"}})},
        ] + [{"role": "assistant", "content": "y" * 2200} for _ in range(24)]
        compacted = st.compact(msgs)
        self.assertIn("CRITICAL_TAIL_DIEU_4_PER_WAREHOUSE", compacted[2]["content"])

    async def test_ui_blocks_duplicate_json_outbox_email_post_with_new_operation_id(self):
        from team_agent.contracts import Request
        from team_agent.ui import handle as ui_handle

        class FakeCtx:
            instruction = "Xử lý tại http://shop.local:8080/"
            async def exec(self, cmd, timeout_ms):
                import shlex
                payload_arg = json.loads(shlex.split(cmd)[-1])
                if payload_arg.get("op") == "observe":
                    return 0, json.dumps({"state": "Quản trị bán hàng", "elements": [], "text": "ok"}), ""
                return 0, json.dumps({"ok": True, "evidence": "POST 201", "api_response": '{"id":1}'}), ""

        ctx = FakeCtx()
        r_obs = await ui_handle(Request(version="2.1", call_id="c0", timeout_ms=5000,
                                        args={"tool": "ui.observe", "target": "shop:/"}), ctx)
        self.assertTrue(r_obs.success, r_obs)
        payload = json.dumps({"path": "/api/v1/outbox", "method": "POST", "json": {
            "to": "a@b.vn", "subject": "Re: X", "body": "Tong cong: 100", "inReplyTo": "M-107",
        }})
        r1 = await ui_handle(Request(version="2.1", call_id="c1", timeout_ms=5000, args={
            "tool": "ui.act", "target": "shop:/", "action": "click", "value": payload,
            "expected_before": "Quản trị bán hàng", "expected_after": "screen_changed", "operation_id": "send-1",
        }), ctx)
        self.assertTrue(r1.success, r1)
        r2 = await ui_handle(Request(version="2.1", call_id="c2", timeout_ms=5000, args={
            "tool": "ui.act", "target": "shop:/", "action": "click", "value": payload,
            "expected_before": "Quản trị bán hàng", "expected_after": "screen_changed", "operation_id": "send-2",
        }), ctx)
        self.assertFalse(r2.success)
        self.assertEqual(r2.error.code, "STATE_CHANGED")

    async def test_ui_rejects_typo_html_form_field_name_before_dispatch(self):
        from team_agent.contracts import Request
        from team_agent.ui import handle as ui_handle

        dispatched = []
        class FakeCtx:
            instruction = "Trả lời thư tại http://mail.local:8080/erp"
            async def exec(self, cmd, timeout_ms):
                import shlex
                p_arg = json.loads(shlex.split(cmd)[-1])
                if p_arg.get("op") == "observe":
                    return 0, json.dumps({
                        "state": "Thư điện tử",
                        "elements": [
                            {"id": "f1", "role": "form", "text": "", "action": "/erp", "method": "POST"},
                            {"id": "i1", "role": "input", "text": "", "form": "f1", "name": "MOI[DEN]"},
                            {"id": "i2", "role": "input", "text": "", "form": "f1", "name": "MOI[NOI_DUNG]"},
                        ],
                        "text": "ok",
                    }), ""
                dispatched.append(p_arg)
                return 0, json.dumps({"ok": True, "evidence": "POST 303"}), ""

        ctx = FakeCtx()
        r0 = await ui_handle(Request(version="2.1", call_id="c0", timeout_ms=5000,
                                     args={"tool": "ui.observe", "target": "mail:/erp"}), ctx)
        self.assertTrue(r0.success, r0)
        r1 = await ui_handle(Request(version="2.1", call_id="c1", timeout_ms=5000, args={
            "tool": "ui.act", "target": "mail:/erp", "action": "click",
            "value": json.dumps({"path": "/erp", "method": "POST", "data": {"MOI[DEN]": "a@b.vn", "MOI[NOI_DUNG": "hi"}}),
            "expected_before": "Thư điện tử", "expected_after": "screen_changed", "operation_id": "op-typo",
        }), ctx)
        self.assertFalse(r1.success)
        self.assertEqual(r1.error.code, "INVALID_INPUT")
        self.assertIn("MOI[NOI_DUNG]", r1.error.message)
        self.assertEqual(dispatched, [])

    def test_screen_geometry_detects_light_gray_css_input_borders(self):
        from team_agent.core.screen import GEOMETRY_SCRIPT
        ns = {}
        exec(GEOMETRY_SCRIPT, ns)
        w, h = 640, 400
        rgb = bytearray(b"\xff" * (3 * w * h))
        for y in (180, 204):
            i = 3 * (w * y + 200)
            rgb[i:i + 220 * 3] = bytes((204, 204, 204)) * 220
        out = ns["screen_geometry"](bytes(rgb), w, h)
        self.assertEqual(out["boxes"], [(310, 192, 220, 24)])

    def test_compact_data_run_code_uses_python_prefix_not_bracket_placeholder(self):
        from team_agent.core.hybrid import RunState, TaskProfile

        prof = TaskProfile.parse("Xử lý tại http://shop.local:8080/ và ghi /app/output/answer.json")
        st = RunState(prof)
        big_code = "rows = read_file('/app/files/data.csv')['rows']\n" + ("x = 1\n" * 400) + "result = len(rows)"
        args = json.dumps({
            "engine": "python",
            "task": "compute all",
            "inputs": ["/app/files/data.csv"],
            "params": {"operation": "transform", "code": big_code},
        })
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            {"role": "assistant", "content": "computing", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "data_run", "arguments": args}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"success": True, "data": {"result": {"value": 1}}})},
        ] + [{"role": "assistant", "content": "step " + ("a" * 3200)} for _ in range(18)]
        compacted = st.compact(msgs)
        c_args = json.loads(compacted[2]["tool_calls"][0]["function"]["arguments"])
        c_code = c_args["params"]["code"]
        self.assertFalse(c_code.strip().startswith("["), c_code)
        self.assertIn("rows = read_file", c_code)
        self.assertLess(len(c_code), 300)

    def test_worker_rejects_bracketed_placeholder_code_with_actionable_error(self):
        import subprocess, sys
        from team_agent.data.worker import WORKER

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "app" / "files").mkdir(parents=True)
            patched = WORKER.replace('_FS_ROOT = Path("/")', f'_FS_ROOT = Path({td!r})')
            payload = json.dumps({
                "version": "2.1",
                "call_id": "t-placeholder",
                "args": {
                    "tool": "data.run",
                    "engine": "python",
                    "task": "compute",
                    "inputs": [],
                    "params": {"operation": "transform", "code": "[script omitted]"},
                },
            })
            proc = subprocess.run([sys.executable, "-I", "-c", patched, payload], text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertFalse(out["success"])
            self.assertIn("placeholder", out["error"]["message"].lower())

    def test_tool_arguments_rejects_malformed_json_string_params_instead_of_wiping(self):
        from team_agent.agent import _tool_arguments

        bad_raw = json.dumps({
            "engine": "python",
            "inputs": ["/app/files/hoa_don_da_tt.csv"],
            "params": '{"operation": "transform", "code": "result = 1"',
        })
        with self.assertRaises(ValueError) as cm:
            _tool_arguments("data.run", bad_raw)
        self.assertIn("params", str(cm.exception).lower())

    def test_prompts_require_reply_and_answer_json_consistency(self):
        from team_agent.core.hybrid import TaskProfile
        from team_agent.core.prompts import build_system_prompt

        prof = TaskProfile.parse("Trả lời thư tại http://mail.local:8080/erp và ghi /app/output/answer.json")
        sys_prompt = build_system_prompt(prof)
        self.assertIn("consistently", sys_prompt.lower())

    def test_profile_guard_rejects_empty_sentinel_list_in_json_array_field(self):
        from team_agent.core.hybrid import TaskProfile

        instr = """Ghi `/app/output/answer.json` theo dạng:
```json
{"hop_le": ["GPKD"], "het_han": []}
```"""
        prof = TaskProfile.parse(instr)
        with self.assertRaises(ValueError) as cm:
            prof.guard("data.write", {
                "path": "/app/output/answer.json",
                "content": {"hop_le": ["GPKD"], "het_han": ["Không"]},
            })
        self.assertIn("[]", str(cm.exception))
        prof.guard("data.write", {
            "path": "/app/output/answer.json",
            "content": {"hop_le": ["GPKD"], "het_han": []},
        })

    async def test_ui_blocks_reworded_duplicate_reply_to_same_recipient_and_in_reply_to(self):
        from team_agent.contracts import Request
        from team_agent.ui import handle as ui_handle

        calls = []
        class FakeCtx:
            instruction = "Trả lời thư tại http://mail.local:8080/erp"
            async def exec(self, cmd, timeout_ms):
                import shlex
                p_arg = json.loads(shlex.split(cmd)[-1])
                if p_arg.get("op") == "observe":
                    st = "Thư điện tử - Đã gửi" if calls else "Thư M-401"
                    return 0, json.dumps({
                        "state": st,
                        "elements": [
                            {"id": "f1", "role": "form", "text": "", "action": "/erp", "method": "POST"},
                            {"id": "i1", "role": "input", "text": "", "form": "f1", "name": "MOI[DEN]"},
                            {"id": "i2", "role": "input", "text": "", "form": "f1", "name": "MOI[TRA_LOI]"},
                            {"id": "i3", "role": "input", "text": "", "form": "f1", "name": "MOI[NOI_DUNG]"},
                        ],
                        "text": st,
                    }), ""
                calls.append(p_arg)
                return 0, json.dumps({"ok": True, "evidence": "POST 303", "response_state": "Thư điện tử - Đã gửi"}), ""

        ctx = FakeCtx()
        r0 = await ui_handle(Request(version="2.1", call_id="c0", timeout_ms=5000,
                                     args={"tool": "ui.observe", "target": "mail:/erp?m=thu&id=M-401"}), ctx)
        self.assertTrue(r0.success, r0)
        r1 = await ui_handle(Request(version="2.1", call_id="c1", timeout_ms=5000, args={
            "tool": "ui.act", "target": "mail:/erp?m=thu&id=M-401", "action": "click",
            "value": json.dumps({"path": "/erp", "method": "POST", "data": {
                "MOI[DEN]": "a@b.vn", "MOI[TRA_LOI]": "M-401", "MOI[NOI_DUNG]": "Body 1",
            }}),
            "expected_before": "Thư M-401", "expected_after": "screen_changed", "operation_id": "reply-1",
        }), ctx)
        self.assertTrue(r1.success, r1)
        r2 = await ui_handle(Request(version="2.1", call_id="c2", timeout_ms=5000, args={
            "tool": "ui.act", "target": "mail:/erp?m=thu&id=M-401", "action": "click",
            "value": json.dumps({"path": "/erp", "method": "POST", "data": {
                "MOI[DEN]": "a@b.vn", "MOI[TRA_LOI]": "M-401", "MOI[NOI_DUNG]": "Body 2 reworded",
            }}),
            "expected_before": "Thư điện tử - Đã gửi", "expected_after": "screen_changed", "operation_id": "reply-2",
        }), ctx)
        self.assertFalse(r2.success)
        self.assertEqual(r2.error.code, "STATE_CHANGED")
        self.assertEqual(len(calls), 1)

    async def test_ui_blocks_reworded_duplicate_json_outbox_reply_with_camelcase_inReplyTo(self):
        from team_agent.contracts import Request
        from team_agent.ui import handle as ui_handle

        calls = []
        class FakeCtx:
            instruction = "Trả lời thư tại http://shop.local:8080/"
            async def exec(self, cmd, timeout_ms):
                import shlex
                p_arg = json.loads(shlex.split(cmd)[-1])
                if p_arg.get("op") == "observe":
                    return 0, json.dumps({"state": "Shop SPA", "elements": [], "text": "ok"}), ""
                calls.append(p_arg)
                return 0, json.dumps({"ok": True, "evidence": "POST 201", "api_response": '{"id": 1}'}), ""

        ctx = FakeCtx()
        await ui_handle(Request(version="2.1", call_id="c0", timeout_ms=5000,
                                args={"tool": "ui.observe", "target": "shop:/"}), ctx)
        r1 = await ui_handle(Request(version="2.1", call_id="c1", timeout_ms=5000, args={
            "tool": "ui.act", "target": "shop:/", "action": "click",
            "value": json.dumps({"path": "/api/v1/outbox", "method": "POST", "json": {
                "to": "a@b.vn", "inReplyTo": "M-107", "subject": "Re: X", "body": "Body 1",
            }}),
            "expected_before": "Shop SPA", "expected_after": "screen_changed", "operation_id": "op-1",
        }), ctx)
        self.assertTrue(r1.success, r1)
        r2 = await ui_handle(Request(version="2.1", call_id="c2", timeout_ms=5000, args={
            "tool": "ui.act", "target": "shop:/", "action": "click",
            "value": json.dumps({"path": "/api/v1/outbox", "method": "POST", "json": {
                "to": "a@b.vn", "inReplyTo": "M-107", "subject": "Re: X", "body": "Body 2 different",
            }}),
            "expected_before": "Shop SPA", "expected_after": "screen_changed", "operation_id": "op-2",
        }), ctx)
        self.assertFalse(r2.success)
        self.assertEqual(r2.error.code, "STATE_CHANGED")
        self.assertEqual(len(calls), 1)

    def test_worker_captures_print_output_when_result_not_assigned(self):
        import subprocess, sys
        from team_agent.data.worker import WORKER

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "app" / "files").mkdir(parents=True)
            patched = WORKER.replace('_FS_ROOT = Path("/")', f'_FS_ROOT = Path({td!r})')
            payload = json.dumps({
                "version": "2.1",
                "call_id": "t-print",
                "args": {
                    "tool": "data.run",
                    "engine": "python",
                    "task": "print fallback",
                    "inputs": [],
                    "params": {"operation": "transform", "code": "print('sum=', 42)"},
                },
            })
            proc = subprocess.run([sys.executable, "-I", "-c", patched, payload], text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertTrue(out["success"], out)
            self.assertEqual(out["data"]["result"]["value"], "sum= 42")

    async def test_ui_rejects_literal_enum_pipe_placeholder_in_gui_and_web_act(self):
        from team_agent.contracts import Request
        from team_agent.ui import handle as ui_handle

        calls = []
        class FakeCtx:
            instruction = "Gửi thư tại http://gui.local:8000"
            async def exec(self, cmd, timeout_ms):
                import shlex
                p_arg = json.loads(shlex.split(cmd)[-1])
                if p_arg.get("op") == "observe":
                    return 0, json.dumps({"state": "gui.local|screen:abc123", "elements": [], "text": "ok"}), ""
                calls.append(p_arg)
                return 0, json.dumps({"ok": True, "evidence": "typed"}), ""

        ctx = FakeCtx()
        await ui_handle(Request(version="2.1", call_id="c0", timeout_ms=5000,
                                args={"tool": "ui.observe", "target": "gui.local:desktop"}), ctx)
        r1 = await ui_handle(Request(version="2.1", call_id="c1", timeout_ms=5000, args={
            "tool": "ui.act", "target": "gui.local:desktop", "action": "type",
            "value": json.dumps({"fields": [{"x": 400, "y": 500, "text": "Kết quả cập nhật: CHAP_NHAN | TU_CHOI"}]}),
            "expected_before": "gui.local|screen:abc123", "expected_after": "screen_changed", "operation_id": "op-enum",
        }), ctx)
        self.assertFalse(r1.success)
        self.assertEqual(r1.error.code, "INVALID_INPUT")
        self.assertIn("placeholder", r1.error.message.lower())
        self.assertEqual(calls, [])

    def test_compact_preserves_1600_char_gui_policy_notes_and_2500_char_data_run(self):
        from team_agent.core.hybrid import RunState, TaskProfile

        prof = TaskProfile.parse("Mở http://gui.local:8000 và ghi /app/output/answer.json")
        st = RunState(prof)
        policy_note = "QUY CHE: " + ("dieu khoan chi tiet " * 70) + "PER_WAREHOUSE_RULE_END"
        self.assertGreater(len(policy_note), 1300)
        self.assertLess(len(policy_note), 1750)
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            {"role": "assistant", "content": policy_note, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "ui_act", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"success": True, "data": {"state": "gui.local|screen:1"}})},
        ] + [{"role": "assistant", "content": "step " + ("x" * 3000)} for _ in range(24)]
        compacted = st.compact(msgs)
        self.assertIn("PER_WAREHOUSE_RULE_END", compacted[2]["content"])

    def test_prompts_guard_draft_status_and_email_spellcheck(self):
        from team_agent.core.hybrid import TaskProfile
        from team_agent.core.prompts import build_system_prompt

        prof = TaskProfile.parse("Mở http://gui.local:8000 và ghi /app/output/answer.json")
        sp = build_system_prompt(prof)
        self.assertIn("spell-check", sp.lower())
        self.assertIn("mới", sp.lower())

    def test_hard_trim_pins_last_data_run_computation_so_mutations_do_not_erase_table(self):
        from team_agent.core.hybrid import RunState, TaskProfile

        prof = TaskProfile.parse("Duyệt tại http://shop.local:8080/ và ghi /app/output/answer.json")
        st = RunState(prof)
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            {"role": "assistant", "content": "computed", "tool_calls": [
                {"id": "dr1", "type": "function", "function": {"name": "data_run", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "dr1", "content": json.dumps({
                "success": True,
                "data": {"result": {"value": {"RECON_TABLE_MARKER": 69850000, "rows": [1, 2, 3, 4]}}},
            })},
        ]
        for i in range(60):
            tid = f"u{i}"
            msgs.append({"role": "assistant", "content": "x" * 1000, "tool_calls": [
                {"id": tid, "type": "function", "function": {"name": "ui_act", "arguments": "{}"}},
            ]})
            msgs.append({"role": "tool", "tool_call_id": tid, "content": json.dumps({
                "success": True, "data": {"verified": True, "state": f"page-{i}", "text": "P" * 2000},
            })})
        trimmed = st.compact(msgs, force=True)
        self.assertIn("RECON_TABLE_MARKER", trimmed[2]["content"])

    async def test_ui_rejects_corrupted_utf8_replacement_char_before_dispatch(self):
        from team_agent.contracts import Request
        from team_agent.ui import handle as ui_handle

        calls = []
        class FakeCtx:
            instruction = "Gửi thư tại http://shop.local:8080/"
            async def exec(self, cmd, timeout_ms):
                import shlex
                p_arg = json.loads(shlex.split(cmd)[-1])
                if p_arg.get("op") == "observe":
                    return 0, json.dumps({"state": "Shop SPA", "elements": [], "text": "ok"}), ""
                calls.append(p_arg)
                return 0, json.dumps({"ok": True, "evidence": "POST 201"}), ""

        ctx = FakeCtx()
        await ui_handle(Request(version="2.1", call_id="c0", timeout_ms=5000,
                                args={"tool": "ui.observe", "target": "shop:/"}), ctx)
        r1 = await ui_handle(Request(version="2.1", call_id="c1", timeout_ms=5000, args={
            "tool": "ui.act", "target": "shop:/", "action": "click",
            "value": json.dumps({"path": "/api/v1/outbox", "method": "POST", "json": {
                "to": "a@b.vn", "subject": "Re: Ch\ufffdt don", "body": "ok",
            }}),
            "expected_before": "Shop SPA", "expected_after": "screen_changed", "operation_id": "op-utf8",
        }), ctx)
        self.assertFalse(r1.success)
        self.assertEqual(r1.error.code, "INVALID_INPUT")
        self.assertEqual(calls, [])

    async def test_ui_form_requests_batch_dispatches_and_blocks_duplicate_replies_upfront(self):
        from team_agent.contracts import Request
        from team_agent.ui import handle as ui_handle

        calls = []
        class FakeCtx:
            instruction = "Xử lý tại http://shop.local:8080/erp"
            async def exec(self, cmd, timeout_ms):
                import shlex
                p_arg = json.loads(shlex.split(cmd)[-1])
                if p_arg.get("op") == "observe":
                    return 0, json.dumps({"state": "ERP Tickets", "elements": [], "text": "ok"}), ""
                calls.append(p_arg)
                return 0, json.dumps({"ok": True, "evidence": "web form batch 2/2 applied", "api_response": '{"completed": 2}'}), ""

        ctx = FakeCtx()
        await ui_handle(Request(version="2.1", call_id="c0", timeout_ms=5000,
                                args={"tool": "ui.observe", "target": "shop:/erp"}), ctx)
        # Duplicate reply inside batch is rejected BEFORE dispatch
        bad = await ui_handle(Request(version="2.1", call_id="c1", timeout_ms=5000, args={
            "tool": "ui.act", "target": "shop:/erp", "action": "click",
            "value": json.dumps({"form_requests": [
                {"path": "/erp", "method": "POST", "data": {"MOI[DEN]": "a@b.vn", "MOI[TRA_LOI]": "M-1", "MOI[NOI_DUNG]": "ok"}},
                {"path": "/erp", "method": "POST", "data": {"MOI[DEN]": "a@b.vn", "MOI[TRA_LOI]": "M-1", "MOI[NOI_DUNG]": "dup"}},
            ]}),
            "expected_before": "ERP Tickets", "expected_after": "screen_changed", "operation_id": "fb-bad",
        }), ctx)
        self.assertFalse(bad.success)
        self.assertEqual(bad.error.code, "STATE_CHANGED")
        self.assertEqual(calls, [])
        # Valid batch of 2 distinct replies succeeds and blocks subsequent duplicate
        ok = await ui_handle(Request(version="2.1", call_id="c2", timeout_ms=5000, args={
            "tool": "ui.act", "target": "shop:/erp", "action": "click",
            "value": json.dumps({"form_requests": [
                {"path": "/erp", "method": "POST", "data": {"MOI[DEN]": "a@b.vn", "MOI[TRA_LOI]": "M-1", "MOI[NOI_DUNG]": "ok1"}},
                {"path": "/erp", "method": "POST", "data": {"MOI[DEN]": "c@d.vn", "MOI[TRA_LOI]": "M-2", "MOI[NOI_DUNG]": "ok2"}},
            ]}),
            "expected_before": "ERP Tickets", "expected_after": "screen_changed", "operation_id": "fb-ok",
        }), ctx)
        self.assertTrue(ok.success, ok)
        self.assertEqual(len(calls), 1)
        dup2 = await ui_handle(Request(version="2.1", call_id="c3", timeout_ms=5000, args={
            "tool": "ui.act", "target": "shop:/erp", "action": "click",
            "value": json.dumps({"path": "/erp", "method": "POST", "data": {"MOI[DEN]": "a@b.vn", "MOI[TRA_LOI]": "M-1", "MOI[NOI_DUNG]": "again"}}),
            "expected_before": "ERP Tickets", "expected_after": "screen_changed", "operation_id": "fb-dup2",
        }), ctx)
        self.assertFalse(dup2.success)
        self.assertEqual(dup2.error.code, "STATE_CHANGED")

    async def test_ui_blocks_duplicate_json_order_lines_post_with_new_operation_id(self):
        from team_agent.contracts import Request
        from team_agent.ui import handle as ui_handle

        calls = []
        class FakeCtx:
            instruction = "Tạo đơn tại http://shop.local:8080/"
            async def exec(self, cmd, timeout_ms):
                import shlex
                p_arg = json.loads(shlex.split(cmd)[-1])
                if p_arg.get("op") == "observe":
                    return 0, json.dumps({"state": "Shop SPA", "elements": [], "text": "ok"}), ""
                calls.append(p_arg)
                return 0, json.dumps({"ok": True, "evidence": "POST 201", "api_response": '{"ok": true}'}), ""

        ctx = FakeCtx()
        await ui_handle(Request(version="2.1", call_id="c0", timeout_ms=5000,
                                args={"tool": "ui.observe", "target": "shop:/"}), ctx)
        payload = json.dumps({"path": "/api/v1/orders/DH-40101/lines", "method": "POST",
                              "json": {"sku": "UPS-SA1000", "quantity": 38, "unitPrice": 2042000}})
        r1 = await ui_handle(Request(version="2.1", call_id="c1", timeout_ms=5000, args={
            "tool": "ui.act", "target": "shop:/", "action": "click", "value": payload,
            "expected_before": "Shop SPA", "expected_after": "screen_changed", "operation_id": "line-1",
        }), ctx)
        self.assertTrue(r1.success, r1)
        r2 = await ui_handle(Request(version="2.1", call_id="c2", timeout_ms=5000, args={
            "tool": "ui.act", "target": "shop:/", "action": "click", "value": payload,
            "expected_before": "Shop SPA", "expected_after": "screen_changed", "operation_id": "line-2",
        }), ctx)
        self.assertFalse(r2.success)
        self.assertEqual(r2.error.code, "STATE_CHANGED")
        self.assertEqual(len(calls), 1)


    async def test_gui_local_blocks_chromium_tab_bar_clicks_y_le_38(self):
        from types import SimpleNamespace
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = "Mở hộp thư trên Chromium tại http://gui.local:8000 để xử lý và ghi `/app/output/answer.json`."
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
            resp("r2", calls=[mkc("c2", "ui_act", {
                "target": "gui.local:desktop", "action": "click", "value": "250,23",
                "expected_before": "gui.local|screen:aaa", "expected_after": "screen_changed", "operation_id": "op-tab",
            })]),
            resp("r3", content="done"),
        ]
        executed = []
        class FakeGW:
            def __init__(self): self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs): return responses.pop(0) if responses else resp("r-end", content="done")
        class FakeEnv:
            async def exec(self, command, timeout_sec): return 0, "", ""
        async def fake_ui(req, ctx):
            if req.args.tool == "ui.act":
                executed.append(req.args.value)
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "screen_changed", "page_state": "gui.local|screen:bbb",
                                    "operation_id": req.args.operation_id, "verified": True},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "gui.local|screen:aaa", "page_state": "gui.local|screen:aaa", "elements": []},
                          evidence=["ok"], error=None)

        with tempfile.TemporaryDirectory() as td:
            gw = FakeGW()
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: gw
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(adapter, {"ui": fake_ui}, trajectory=trajectory)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), SimpleNamespace())
            self.assertEqual(executed, [])
            evs = json.loads((Path(td) / "trajectory.json").read_text(encoding="utf-8"))["events"]
            errs = [str(e.get("result", "")) for e in evs if e.get("type") == "tool"]
            self.assertTrue(any("ctrl+1" in e and "y<=38" in e for e in errs), errs)


    def test_hybrid_compact_pins_last_4_data_runs_on_hard_trim(self):
        from team_agent.core.hybrid import RunState, TaskProfile
        st = RunState(TaskProfile.parse("Xử lý thư tại http://shop.local:8080 và ghi `/app/output/answer.json`."))
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "instr"}]
        for i in range(1, 5):
            msgs.append({"role": "assistant", "content": f"step {i}", "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "data_run", "arguments": "{}"}}]})
            msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": json.dumps({"success": True, "data": {"result": {"tag": f"MAIL_BATCH_{i}", "pad": "a" * 80}}})})
        for j in range(5, 25):
            msgs.append({"role": "assistant", "content": "obs " + ("b" * 300), "tool_calls": [{"id": f"o{j}", "type": "function", "function": {"name": "ui_observe", "arguments": "{}"}}]})
            msgs.append({"role": "tool", "tool_call_id": f"o{j}", "content": json.dumps({"success": True, "data": {"state": f"page-{j}", "elements": [], "text": "x" * 200}})})
        out = st.compact(msgs, force=True)
        joined = " ".join(str(m.get("content", "")) for m in out)
        for i in range(1, 5):
            self.assertIn(f"MAIL_BATCH_{i}", joined)


    async def test_gui_local_blocks_browser_kill_keys_and_consecutive_same_xy_click_loop(self):
        from types import SimpleNamespace
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = "Mở hộp thư trên Chromium tại http://gui.local:8000 để xử lý và ghi `/app/output/answer.json`."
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
            resp("r2", calls=[mkc("c2", "ui_act", {"target": "gui.local:desktop", "action": "key", "value": "ctrl+shift+w", "expected_before": "gui.local|screen:s0", "expected_after": "screen_changed", "operation_id": "k1"})]),
            resp("r3", calls=[mkc("c3", "ui_act", {"target": "gui.local:desktop", "action": "key", "value": "alt+f4", "expected_before": "gui.local|screen:s0", "expected_after": "screen_changed", "operation_id": "k2"})]),
            resp("r4", calls=[mkc("c4", "ui_act", {"target": "gui.local:desktop", "action": "click", "value": "87,316", "expected_before": "gui.local|screen:s0", "expected_after": "screen_changed", "operation_id": "clk1"})]),
            resp("r5", calls=[mkc("c5", "ui_act", {"target": "gui.local:desktop", "action": "key", "value": "ctrl+1", "expected_before": "gui.local|screen:s1", "expected_after": "screen_changed", "operation_id": "back1"})]),
            resp("r6", calls=[mkc("c6", "ui_act", {"target": "gui.local:desktop", "action": "click", "value": "88,315", "expected_before": "gui.local|screen:s2", "expected_after": "screen_changed", "operation_id": "clk2"})]),
            resp("r7", calls=[mkc("c7", "ui_act", {"target": "gui.local:desktop", "action": "key", "value": "ctrl+1", "expected_before": "gui.local|screen:s3", "expected_after": "screen_changed", "operation_id": "back2"})]),
            # 3rd consecutive click at same (87,316) across changing screen hashes must be blocked!
            resp("r8", calls=[mkc("c8", "ui_act", {"target": "gui.local:desktop", "action": "click", "value": "87,316", "expected_before": "gui.local|screen:s4", "expected_after": "screen_changed", "operation_id": "clk3"})]),
            resp("r9", content="done"),
        ]
        dispatched = []
        class FakeGW:
            def __init__(self): self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs): return responses.pop(0) if responses else resp("r-end", content="done")
        class FakeEnv:
            async def exec(self, command, timeout_sec): return 0, "", ""
        async def fake_ui(req, ctx):
            if req.args.tool == "ui.act":
                dispatched.append(req.args.operation_id)
                return Result(version="2.1", call_id=req.call_id, success=True,
                              data={"state": "screen_changed", "page_state": f"gui.local|screen:s{len(dispatched)}",
                                    "operation_id": req.args.operation_id, "verified": True},
                              evidence=["ok"], error=None)
            return Result(version="2.1", call_id=req.call_id, success=True,
                          data={"state": "gui.local|screen:s0", "page_state": "gui.local|screen:s0", "elements": []},
                          evidence=["ok"], error=None)

        with tempfile.TemporaryDirectory() as td:
            gw = FakeGW()
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: gw
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(adapter, {"ui": fake_ui}, trajectory=trajectory)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), SimpleNamespace())
            self.assertEqual(dispatched, ["clk1", "back1", "clk2", "back2"])


    async def test_qa_verify_strips_stray_scheme_prefix_on_app_artifact(self):
        from types import SimpleNamespace
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = "Ghi `/app/output/answer.json`."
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
            resp("r1", calls=[mkc("c1", "data_write", {"path": "/app/output/answer.json", "content": {"ok": 1}})]),
            resp("r2", calls=[mkc("c2", "qa_verify", {"artifact": "json:/app/output/answer.json", "expected": {"ok": 1}, "observed": {}, "evidence": ["instruction:Ghi `/app/output/answer.json`."]})]),
            resp("r3", content="done"),
        ]
        seen_art = []
        class FakeGW:
            def __init__(self): self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs): return responses.pop(0) if responses else resp("r-end", content="done")
        class FakeEnv:
            async def exec(self, command, timeout_sec): return 0, "", ""
        async def fake_data(req, ctx):
            return Result(version="2.1", call_id=req.call_id, success=True, data={"path": "/app/output/answer.json", "verified": True}, evidence=["ok"], error=None)
        async def fake_qa(req, ctx):
            seen_art.append(req.args.artifact)
            return Result(version="2.1", call_id=req.call_id, success=True, data={"verdict": "PASS", "issues": []}, evidence=["ok"], error=None)

        with tempfile.TemporaryDirectory() as td:
            gw = FakeGW()
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: gw
            agent.model_name = "fake-model"
            agent.logs_dir = Path(td)
            agent._new_core = lambda adapter, trajectory: Core(adapter, {"data": fake_data, "qa": fake_qa}, trajectory=trajectory)
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), SimpleNamespace())
            self.assertEqual(seen_art, ["/app/output/answer.json"])


if __name__ == "__main__":
    unittest.main()
