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

if __name__ == "__main__":
    unittest.main()
