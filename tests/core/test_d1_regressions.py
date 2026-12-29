"""Regression tests for D1/GUI/QA/data fixes."""
import http.server
import json
import threading
import unittest

from team_agent.contracts import Act, Observe, Request, Result, check
from team_agent.core import Core
from team_agent.core.hybrid import RunState, TaskProfile
from team_agent import data, qa
from team_agent.ui.validation import confirmed
from tests.ui.test_driver import SubprocessDriverContext


class ShopRedirectAndTwoStepTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.events.append(("GET", self.path))
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                if self.path == "/admin/kho/kiem-ke":
                    body = (
                        "<title>Kiem ke</title>"
                        "<form id='f1' action='/admin/kho/kiem-ke' method='POST'>"
                        "<input name='sku' value='A1'></form>"
                    )
                elif self.path == "/admin/kho/phieu/DC-1":
                    body = "<title>Phieu DC-1</title><p>Da lap phieu DC-1</p>"
                elif self.path == "/quan-ly/hang-hoa/xem?ma=SP1":
                    body = (
                        "<title>Mat hang SP1</title>"
                        "<form id='f2' action='/quan-ly/hang-hoa/doi-gia' method='POST'>"
                        "<input type='hidden' name='ma' value='SP1'>"
                        "<input name='gia' value='100'></form>"
                    )
                else:
                    body = "<title>OK</title><p>Saved</p>"
                self.wfile.write(body.encode("utf-8"))

            def do_POST(self):
                outer.events.append(("POST", self.path))
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8")
                if self.path == "/admin/kho/kiem-ke":
                    self.send_response(303)
                    self.send_header("Location", "/admin/kho/phieu/DC-1")
                    self.end_headers()
                    return
                if self.path == "/quan-ly/hang-hoa/doi-gia" and "confirm=1" not in raw:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write((
                        "<title>Xac nhan thao tac</title>"
                        "<form id='confirm' action='/quan-ly/hang-hoa/doi-gia' method='POST'>"
                        "<input type='hidden' name='ma' value='SP1'>"
                        "<input type='hidden' name='confirm' value='1'></form>"
                    ).encode("utf-8"))
                    return
                self.send_response(303)
                self.send_header("Location", "/quan-ly/hang-hoa/xem?ma=SP1&ok=1")
                self.end_headers()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        ctx = SubprocessDriverContext(
            env_overrides={"TEAM_WEB_BASE_URLS": json.dumps({"shop": base}),
                           "TEAM_SESSION_FILE": "missing-synthetic-session"},
            allowed_channels={"shop"}, allowed_hosts={"127.0.0.1"},
        )
        self.addCleanup(ctx.cleanup)
        self.core = Core(ctx)

    async def test_shop_post_303_to_new_resource_path_succeeds(self):
        obs = await self.core.call(tool="ui.observe", target="shop:/admin/kho/kiem-ke")
        self.assertTrue(obs.success)
        act = await self.core.call(
            tool="ui.act", target="shop:/admin/kho/kiem-ke", action="click",
            operation_id="op-303", expected_before="Kiem ke", expected_after="screen_changed",
            value=json.dumps({"path": "/admin/kho/kiem-ke", "method": "POST", "data": {"sku": "A1"}}),
        )
        self.assertTrue(act.success, act.error)
        self.assertFalse(self.core.blocked)
        self.assertIn(("GET", "/admin/kho/phieu/DC-1"), self.events)

    async def test_two_step_confirmation_form_accepts_response_state(self):
        obs = await self.core.call(tool="ui.observe", target="shop:/quan-ly/hang-hoa/xem?ma=SP1")
        self.assertTrue(obs.success)
        step1 = await self.core.call(
            tool="ui.act", target="shop:/quan-ly/hang-hoa/xem?ma=SP1", action="click",
            operation_id="op-step1", expected_before="Mat hang SP1", expected_after="screen_changed",
            value=json.dumps({"path": "/quan-ly/hang-hoa/doi-gia", "method": "POST",
                              "data": {"ma": "SP1", "gia": "200"}}),
        )
        self.assertTrue(step1.success, step1.error)
        self.assertEqual(step1.data.get("response_state"), "Xac nhan thao tac")
        step2 = await self.core.call(
            tool="ui.act", target="shop:/quan-ly/hang-hoa/xem?ma=SP1", action="click",
            operation_id="op-step2", expected_before="Xac nhan thao tac", expected_after="screen_changed",
            value=json.dumps({"path": "/quan-ly/hang-hoa/doi-gia", "method": "POST",
                              "data": {"ma": "SP1", "confirm": "1"}}),
        )
        self.assertTrue(step2.success, step2.error)
        self.assertFalse(self.core.blocked)


class GuiPollingAndRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_gui_screen_changed_polls_and_unchanged_does_not_brick(self):
        class FakeGuiCtx:
            def __init__(self, hashes):
                self.hashes = list(hashes)
                self.idx = 0

            async def exec(self, command, timeout_ms):
                import shlex
                payload = json.loads(shlex.split(command)[-1])
                if payload["op"] == "observe":
                    h = self.hashes[min(self.idx, len(self.hashes) - 1)]
                    self.idx += 1
                    return 0, json.dumps({
                        "state": f"gui.local|screen:{h}", "screen_hash": h,
                        "elements": [{"id": "desktop", "role": "window", "text": "gui"}],
                        "record_id": "desktop", "evidence": f"sha={h}",
                    }), ""
                if payload["op"] == "act":
                    return 0, json.dumps({"ok": True, "evidence": "clicked"}), ""
                return 1, "{}", "bad"

        # Changes on poll #2 (delayed render) -> succeeds!
        core1 = Core(FakeGuiCtx(["aaa", "aaa", "bbb"]))
        res1 = await core1.call(
            tool="ui.act", target="gui.local:desktop", action="click", value="100,200",
            expected_before="gui.local|screen:aaa", expected_after="screen_changed", operation_id="g1",
        )
        self.assertTrue(res1.success, res1.error)
        self.assertFalse(core1.blocked)

        # Unchanged even after polling -> VERIFY_FAILED, NOT UNKNOWN_EFFECT, core NOT blocked!
        core2 = Core(FakeGuiCtx(["aaa", "aaa", "aaa", "aaa", "aaa"]))
        res2 = await core2.call(
            tool="ui.act", target="gui.local:desktop", action="scroll", value="down",
            expected_before="gui.local|screen:aaa", expected_after="screen_changed", operation_id="g2",
        )
        self.assertFalse(res2.success)
        self.assertEqual(res2.error.code, "VERIFY_FAILED")
        self.assertFalse(core2.blocked)

    def test_confirmed_accepts_screen_changed_on_new_state(self):
        act = Act(tool="ui.act", target="gui.local:desktop", action="click", value="10,10",
                  expected_before="gui.local|screen:aaa", expected_after="screen_changed", operation_id="g3")
        obs = Observe(tool="ui.observe", target="gui.local:desktop")
        res = Result(version="2.1", call_id="c1", success=True,
                     data={"state": "gui.local|screen:bbb", "elements": []},
                     evidence=["fresh"], error=None)
        self.assertTrue(confirmed(act, obs, res))


class QaAndHybridRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_qa_normalizes_instruction_whitespace(self):
        class Ctx:
            instruction = "Ghi ket qua\nvao   /app/output/answer.json"
            async def exec(self, command, timeout_ms):
                return 0, '{"ok": true}', ""

        req = Request(version="2.1", call_id="q1", timeout_ms=5000, args={
            "tool": "qa.verify", "artifact": "/app/output/answer.json",
            "expected": {"ok": True}, "observed": {},
            "evidence": ["instruction:Ghi ket qua vao /app/output/answer.json"],
            "uncertain": [],
        })
        res = check(req, await qa.handle(req, Ctx()))
        self.assertEqual(res.data["verdict"], "PASS")

    def test_hybrid_clears_repairs_on_pass(self):
        st = RunState(TaskProfile.parse("Write /app/output/a.json"))
        fail_res = Result(version="2.1", call_id="1", success=True,
                          data={"verdict": "BLOCKED", "issues": ["err"]}, evidence=["e"], error=None)
        pass_res = Result(version="2.1", call_id="2", success=True,
                          data={"verdict": "PASS", "issues": []}, evidence=["e"], error=None)
        st.record("qa.verify", {"artifact": "/app/output/a.json"}, fail_res)
        self.assertEqual(st.repairs.get("/app/output/a.json"), 1)
        st.record("qa.verify", {"artifact": "/app/output/a.json"}, pass_res)
        self.assertNotIn("/app/output/a.json", st.repairs)





    async def test_qa_matches_case_insensitive_instruction_excerpt_ge_15_chars(self):
        class Ctx:
            instruction = "Với mỗi phiếu của Phòng Kế toán: duyệt hoặc từ chối theo quy chế."
            async def exec(self, command, timeout_ms):
                return 0, '{"ok": true}', ""

        req = Request(version="2.1", call_id="q2", timeout_ms=5000, args={
            "tool": "qa.verify", "artifact": "/app/output/answer.json",
            "expected": {"ok": True}, "observed": {},
            "evidence": ["instruction:với mỗi phiếu của phòng kế toán: duyệt hoặc từ chối"],
            "uncertain": [],
        })
        res = check(req, await qa.handle(req, Ctx()))
        self.assertEqual(res.data["verdict"], "PASS")

class GuiActionSchemaTests(unittest.TestCase):
    def test_build_gui_action_matches_btc_env_api_schema(self):
        from team_agent.ui.driver import DRIVER_SOURCE
        ns = {}
        exec(DRIVER_SOURCE, ns)
        build = ns["_build_gui_action"]
        self.assertEqual(build("click", "420,300"), {"type": "click", "x": 420, "y": 300})
        self.assertEqual(build("double_click", "100,200"), {"type": "double_click", "x": 100, "y": 200})
        self.assertEqual(build("drag", "10,20->30,40"), {"type": "drag", "x": 10, "y": 20, "to_x": 30, "to_y": 40})
        self.assertEqual(build("type", "hello"), {"type": "type", "text": "hello"})
        self.assertEqual(build("key", "Ctrl+S"), {"type": "key", "keys": ["ctrl", "s"]})
        self.assertEqual(build("scroll", "640,360,-4"), {"type": "scroll", "x": 640, "y": 360, "dy": -4})
        self.assertEqual(build("scroll", "down"), {"type": "scroll", "x": 640, "y": 360, "dy": 3})
        self.assertEqual(build("wait", "500"), {"type": "wait", "seconds": 0.5})
        self.assertEqual(build("wait", "2"), {"type": "wait", "seconds": 2.0})


    def test_qa_verify_missing_source_hint_gives_concrete_instruction_excerpt_when_no_files(self):
        from team_agent.contracts import Request, Verify
        from team_agent.qa import handle as qa_handle
        class FakeCtx:
            sources = set()
            instruction = "Bạn là kế toán trưởng.\nHãy xử lý tất cả phiếu chi của Phòng Kỹ thuật đang chờ duyệt."
            async def exec(self, cmd, timeout_ms):
                return 0, '{"ok": true}', ''
        req = Request(
            version="2.1", call_id="c1", timeout_ms=5000,
            args=Verify(
                tool="qa.verify", artifact="/app/output/answer.json",
                expected={"ok": True}, observed={"ok": True},
                evidence=["/app/output/answer.json"], uncertain=[],
            ),
        )
        import asyncio
        res = asyncio.run(qa_handle(req, FakeCtx()))
        self.assertEqual(res.data["verdict"], "BLOCKED")
        joined = " ".join(res.data["issues"])
        self.assertIn("instruction:Bạn là kế toán trưởng.", joined)

    def test_qa_verify_ui_mismatch_returns_exact_observed_state_hint(self):
        import asyncio
        from team_agent.contracts import Request, Verify
        from team_agent.qa import handle as qa_handle
        class FakeCtx:
            sources = set()
            instruction = "Bạn là kế toán trưởng của Công ty Cổ phần Vật tư Đông Đô."
            async def readback(self, target, timeout_ms):
                return {"state": "gui.local|screen:abc123", "elements": []}
        req = Request(
            version="2.1", call_id="c2", timeout_ms=5000,
            args=Verify(
                tool="qa.verify", artifact="ui:gui.local:desktop",
                expected={"PC-4526": "TC"}, observed={},
                evidence=["instruction:Bạn là kế toán trưởng của Công ty Cổ phần Vật tư Đông Đô."],
                uncertain=[], mode="subset",
            ),
        )
        res = asyncio.run(qa_handle(req, FakeCtx()))
        self.assertNotEqual(res.data["verdict"], "PASS")
        joined = " ".join(res.data["issues"])
        self.assertIn("gui.local|screen:abc123", joined)
        self.assertIn("mode='subset'", joined)

if __name__ == "__main__":
    unittest.main()
