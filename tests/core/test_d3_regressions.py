"""Regression tests for D3 fixes: batched multi-page OCR, v-flash vision routing, output_dirs completion, config readback."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from team_agent.contracts import Request, check
from team_agent.core.hybrid import RunState, TaskProfile
from team_agent.doc import handle as doc_handle
from team_agent.qa.readback import file_command


class D3DocBatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_raw_text_multi_page_scan_uses_single_infer_call(self):
        class FakeCtx:
            def __init__(self):
                self.calls = []
                self.cleaned = False

            async def exec(self, command, timeout_ms):
                if command.startswith("rm "):
                    self.cleaned = True
                    return 0, "", ""
                return 0, json.dumps({"pages": [[1, "", True], [2, "", True], [3, "", True], [4, "", True]], "count": 4}), ""

            async def infer(self, prompt, images, timeout_ms):
                self.calls.append((prompt, images, timeout_ms))
                return "[Page 1]\nNguyễn Đức Thắng [✓]\n[Page 2]\nDone"

        ctx = FakeCtx()
        req = Request(
            version="2.1",
            call_id="d1",
            timeout_ms=30000,
            args={"tool": "doc.extract", "path": "/app/files/scan4.pdf", "fields": ["text"], "pages": None},
        )
        res = check(req, await doc_handle(req, ctx))
        self.assertTrue(res.success, res)
        # All 4 scanned pages sent in ONE single vision call (not 4 sequential calls + 1 JSON call)
        self.assertEqual(len(ctx.calls), 1)
        self.assertEqual(len(ctx.calls[0][1]), 4)
        self.assertIn("Nguyễn Đức Thắng [✓]", res.data["values"]["text"])
        self.assertTrue(ctx.cleaned)

    async def test_raw_text_png_avoids_json_parse_fragility(self):
        class FakeCtx:
            def __init__(self):
                self.calls = []

            async def exec(self, command, timeout_ms):
                return 0, json.dumps({"pages": [[1, "", True]]}), ""

            async def infer(self, prompt, images, timeout_ms):
                self.calls.append((prompt, images))
                return "Plain table with unescaped \"quotes\" and [✗] mark"

        ctx = FakeCtx()
        req = Request(
            version="2.1",
            call_id="d2",
            timeout_ms=30000,
            args={"tool": "doc.extract", "path": "/app/files/table.png", "fields": ["text"], "pages": None},
        )
        res = check(req, await doc_handle(req, ctx))
        self.assertTrue(res.success, res)
        self.assertEqual(len(ctx.calls), 1)
        self.assertEqual(ctx.calls[0][1], ["/app/files/table.png"])
        self.assertIn("unescaped \"quotes\"", res.data["values"]["text"])


class D3OutputDirsAndReadbackTests(unittest.TestCase):
    def test_output_dirs_writes_complete_once_answer_json_verified(self):
        instr = (
            "Xuất toàn bộ các tệp cấu hình sang `/app/output/config/`. "
            "Ghi báo cáo vào `/app/output/answer.json`."
        )
        profile = TaskProfile.parse(instr)
        self.assertIn("/app/output/config/", profile.output_dirs)
        self.assertIn("/app/output/answer.json", profile.outputs)
        st = RunState(profile)
        ok = SimpleNamespace(success=True, data={"verified": True})
        st.record("data.write", {"path": "/app/output/config/portal.env", "content": "PORT=8080\n"}, ok)
        st.record("data.write", {"path": "/app/output/config/cron.jobs", "content": "* * * * * true\n"}, ok)
        st.record("data.write", {"path": "/app/output/answer.json", "content": {"da_ap_dung": []}}, ok)
        # Still incomplete before answer.json passes qa.verify
        self.assertFalse(st.complete())
        st.record("qa.verify", {"artifact": "/app/output/answer.json", "mode": "exact"},
                  SimpleNamespace(success=True, data={"verdict": "PASS"}))
        self.assertTrue(st.complete())

    def test_readback_accepts_config_extensions(self):
        for ext in (".env", ".conf", ".service", ".jobs", ".ini"):
            cmd = file_command(f"/app/output/config/portal{ext}", False)
            self.assertIn(f"config/portal{ext}", cmd)




class D3Round2Tests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_doc_extract_with_extra_paths_and_partial_error(self):
        class FakeCtx:
            def __init__(self):
                self.infer_calls = []

            async def exec(self, command, timeout_ms):
                if command.startswith("rm "):
                    return 0, "", ""
                if "bad.png" in command:
                    return 0, json.dumps({"error": "format"}), ""
                return 0, json.dumps({"pages": [[1, "", True]], "count": 1}), ""

            async def infer(self, prompt, images, timeout_ms):
                self.infer_calls.append(images)
                return f"OCR({images[0]})"

        ctx = FakeCtx()
        req = Request(
            version="2.1",
            call_id="b1",
            timeout_ms=30000,
            args={
                "tool": "doc.extract",
                "path": "/app/files/a.png",
                "extra_paths": ["/app/files/bad.png", "/app/files/b.png"],
                "fields": ["text"],
                "pages": None,
            },
        )
        res = check(req, await doc_handle(req, ctx))
        self.assertTrue(res.success, res)
        txt = res.data["values"]["text"]
        self.assertIn("=== FILE: /app/files/a.png ===", txt)
        self.assertIn("OCR(/app/files/a.png)", txt)
        self.assertIn("=== FILE: /app/files/bad.png ===", txt)
        self.assertIn("[UNREADABLE:", txt)
        self.assertIn("=== FILE: /app/files/b.png ===", txt)
        self.assertIn("OCR(/app/files/b.png)", txt)

    def test_copy_batch_stringified_content_parsed_without_json_extension(self):
        from team_agent.agent import _tool_arguments

        raw = json.dumps({
            "path": "/app/output/han_che/batch",
            "content": '{"operation": "copy_batch", "items": [{"source": "/app/files/a.txt", "path": "/app/output/han_che/a.txt"}]}',
        })
        parsed = _tool_arguments("data.write", raw)
        self.assertIsInstance(parsed["content"], dict)
        self.assertEqual(parsed["content"]["operation"], "copy_batch")



class D3RuntimeAndCompletionTests(unittest.IsolatedAsyncioTestCase):
    def test_python_transform_datetime_strptime_works_in_worker(self):
        import subprocess
        import sys
        from team_agent.data.worker import WORKER

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "app" / "files").mkdir(parents=True)
            patched = WORKER.replace('_FS_ROOT = Path("/")', f'_FS_ROOT = Path({td!r})')
            payload = json.dumps({
                "version": "2.1",
                "call_id": "t-strptime",
                "args": {
                    "tool": "data.run",
                    "engine": "python",
                    "task": "parse ts",
                    "inputs": [],
                    "params": {
                        "operation": "transform",
                        "code": (
                            "from datetime import datetime, timedelta\n"
                            "dt = datetime.strptime('2026-04-12T05:20:56', '%Y-%m-%dT%H:%M:%S') + timedelta(hours=7)\n"
                            "result = dt.strftime('%Y-%m-%d %H:%M:%S')\n"
                        ),
                    },
                },
            })
            proc = subprocess.run([sys.executable, "-I", "-c", patched, payload], text=True, capture_output=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertTrue(out["success"], out)
            self.assertEqual(out["data"]["result"]["value"], "2026-04-12 12:20:56")

    def test_qa_verify_tool_schema_excludes_schema_mode(self):
        from team_agent.agent import _OPENAI_TOOLS
        qa_tool = next(t for t in _OPENAI_TOOLS if t["function"]["name"] == "qa_verify")
        modes = qa_tool["function"]["parameters"]["properties"]["mode"]["enum"]
        self.assertNotIn("schema", modes)
        self.assertEqual(set(modes), {"exact", "subset", "numeric"})

    async def test_agent_nudges_when_output_dir_still_empty_after_answer_verified(self):
        from team_agent.agent import TeamAgent
        from team_agent.contracts import Result
        from team_agent.core import Core

        instr = (
            "Khôi phục các tệp hợp lệ sang `/app/output/khoi_phuc/`. "
            "Ghi báo cáo tổng hợp vào `/app/output/answer.json`."
        )
        seen_requests = []

        def make_resp(rid, calls=None, content=None):
            return SimpleNamespace(
                id=rid,
                model="fake-model",
                usage=SimpleNamespace(total_tokens=15),
                choices=[SimpleNamespace(
                    finish_reason="tool_calls" if calls else "stop",
                    message=SimpleNamespace(content=content, tool_calls=list(calls or [])),
                )],
            )

        def make_call(cid, name, args):
            return SimpleNamespace(
                id=cid, type="function",
                function=SimpleNamespace(name=name, arguments=json.dumps(args)),
            )

        responses = [
            make_resp("r1", calls=[make_call("c1", "data_write", {
                "path": "/app/output/answer.json",
                "content": {"ban_hong": [], "tu_choi": []},
            })]),
            make_resp("r2", calls=[make_call("c2", "qa_verify", {
                "artifact": "/app/output/answer.json",
                "expected": {"ban_hong": [], "tu_choi": []},
                "observed": {"ban_hong": [], "tu_choi": []},
                "evidence": ["/app/files/yeu_cau.txt"],
                "uncertain": [],
                "mode": "exact",
            })]),
            # Model prematurely stops without extracting files to /app/output/khoi_phuc/
            make_resp("r3", content="Done with answer.json"),
            # After nudge, model writes into /app/output/khoi_phuc/
            make_resp("r4", calls=[make_call("c4", "data_write", {
                "path": "/app/output/khoi_phuc/doc.txt",
                "content": "restored",
            })]),
            make_resp("r5", content="All files restored and verified."),
        ]

        class FakeGW:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            async def create(self, **kwargs):
                seen_requests.append(kwargs["messages"])
                return responses.pop(0)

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
            ctx = SimpleNamespace(metadata={})
            with patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}, clear=False):
                await agent.run(instr, FakeEnv(), ctx)
            traj = json.loads((Path(td) / "trajectory.json").read_text(encoding="utf-8"))
            self.assertEqual(traj["events"][-1]["status"], "PASS", traj["events"][-3:])
            all_text = " ".join(str(m.get("content", "")) for req in seen_requests for m in req if m.get("role") == "user")
            self.assertIn("/app/output/khoi_phuc/", all_text)


    async def test_qa_verify_accepts_read_input_directory_in_evidence_and_hints_on_bad_path(self):
        from team_agent import qa

        class Ctx:
            sources = {"/app/chia_se/a.txt", "/app/files/rule.pdf"}
            instruction = "Sort files into /app/output/answer.json"
            async def exec(self, command, timeout_ms):
                if command.startswith("test -f"):
                    return 0, "", ""
                return 0, json.dumps({"trung_lap": [], "giu_lai": []}), ""

        req_ok = Request(
            version="2.1", call_id="qa-dir-ok", timeout_ms=5000,
            args={
                "tool": "qa.verify",
                "artifact": "/app/output/answer.json",
                "expected": {"trung_lap": [], "giu_lai": []},
                "observed": {"trung_lap": [], "giu_lai": []},
                "evidence": ["/app/chia_se/", "/app/files/rule.pdf"],
                "uncertain": [],
                "mode": "exact",
            },
        )
        res_ok = check(req_ok, await qa.handle(req_ok, Ctx()))
        self.assertEqual(res_ok.data["verdict"], "PASS", res_ok.data)

        req_bad = Request(
            version="2.1", call_id="qa-bad-ev", timeout_ms=5000,
            args={
                "tool": "qa.verify",
                "artifact": "/app/output/answer.json",
                "expected": {"trung_lap": [], "giu_lai": []},
                "observed": {"trung_lap": [], "giu_lai": []},
                "evidence": ["/app/output/other.json"],
                "uncertain": [],
                "mode": "exact",
            },
        )
        res_bad = check(req_bad, await qa.handle(req_bad, Ctx()))
        self.assertEqual(res_bad.data["verdict"], "BLOCKED", res_bad.data)
        joined = " ".join(res_bad.data["issues"])
        self.assertIn("/app/output/other.json", joined)
        self.assertIn("/app/files/rule.pdf", joined)

    async def test_qa_verify_json_missing_key_returns_observed_keys_hint(self):
        from team_agent import qa

        class Ctx:
            sources = {"/app/files/rule.pdf"}
            instruction = "Write /app/output/answer.json"
            async def exec(self, command, timeout_ms):
                if command.startswith("test -f"):
                    return 0, "", ""
                return 0, json.dumps({"tep_du_lieu_ca_nhan": [{"tep": "a.txt", "loai": ["SDT"]}], "khong_chuyen": []}), ""

        req = Request(
            version="2.1", call_id="qa-json-hint", timeout_ms=5000,
            args={
                "tool": "qa.verify",
                "artifact": "/app/output/answer.json",
                "expected": {"tep_du_lieu_ca_nhan_count": 1},
                "observed": {},
                "evidence": ["/app/files/rule.pdf"],
                "uncertain": [],
                "mode": "exact",
            },
        )
        res = check(req, await qa.handle(req, Ctx()))
        self.assertEqual(res.data["verdict"], "BLOCKED", res.data)
        joined = " ".join(res.data["issues"])
        self.assertIn("top-level keys ['khong_chuyen', 'tep_du_lieu_ca_nhan']", joined)

    async def test_batch_doc_extract_isolates_single_file_connection_error(self):
        class APIConnectionError(Exception):
            pass

        class FakeCtx:
            async def exec(self, command, timeout_ms):
                if command.startswith("rm "):
                    return 0, "", ""
                return 0, json.dumps({"pages": [[1, "", True]], "count": 1}), ""

            async def infer(self, prompt, images, timeout_ms):
                if "flaky.png" in images[0]:
                    raise APIConnectionError("connection dropped")
                return f"OCR({images[0]})"

        req = Request(
            version="2.1", call_id="b-conn", timeout_ms=30000,
            args={
                "tool": "doc.extract",
                "path": "/app/files/good.png",
                "extra_paths": ["/app/files/flaky.png"],
                "fields": ["text"],
                "pages": None,
            },
        )
        res = check(req, await doc_handle(req, FakeCtx()))
        self.assertTrue(res.success, res)
        txt = res.data["values"]["text"]
        self.assertIn("OCR(/app/files/good.png)", txt)
        self.assertIn("[UNREADABLE:", txt)

    def test_compact_pins_up_to_six_early_doc_extracts(self):
        profile = TaskProfile.parse("Write /app/output/answer.json")
        st = RunState(profile)
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "instr"},
        ]
        # 5 distinct early doc.extract tool outputs + enough filler to exceed compaction threshold
        for i in range(5):
            msgs.append({"role": "assistant", "content": None, "tool_calls": [{"id": f"d{i}", "type": "function", "function": {"name": "doc_extract", "arguments": "{}"}}]})
            msgs.append({"role": "tool", "tool_call_id": f"d{i}", "content": json.dumps({"data": {"values": {"text": f"DOC_RULE_{i}_MARKER " + ("x" * 1800)}}})})
        for j in range(40):
            msgs.append({"role": "assistant", "content": "step " + ("y" * 2000), "tool_calls": [{"id": f"r{j}", "type": "function", "function": {"name": "data_run", "arguments": "{}"}}]})
            msgs.append({"role": "tool", "tool_call_id": f"r{j}", "content": json.dumps({"data": {"result": {"v": "z" * 4000}}})})
        compacted = st.compact(msgs, force=False)
        blob = json.dumps(compacted, ensure_ascii=False)
        for i in range(5):
            self.assertIn(f"DOC_RULE_{i}_MARKER", blob)

    async def test_ui_subset_readback_tolerates_blinking_cursor_screen_hash_drift(self):
        from team_agent import qa

        class Ctx:
            sources = set()
            instruction = "Mở màn hình :99 và nhập thông tin hóa đơn rồi bấm Lưu đáp án."
            async def readback(self, target, timeout_ms):
                return {"state": "window:2097202|screen:f34b38d91d1b", "elements": [{"id": "2097202", "role": "window", "text": "2097202"}]}

        req_ok = Request(
            version="2.1", call_id="ui-blink-ok", timeout_ms=5000,
            args={
                "tool": "qa.verify",
                "artifact": "ui:xvfb:99:current",
                "expected": {"state": "window:2097202|screen:267ee0936cd8"},
                "observed": {},
                "evidence": ["instruction:Mở màn hình :99 và nhập thông tin hóa đơn"],
                "uncertain": [],
                "mode": "subset",
            },
        )
        res_ok = check(req_ok, await qa.handle(req_ok, Ctx()))
        self.assertEqual(res_ok.data["verdict"], "PASS", res_ok.data)

        req_wrong_win = Request(
            version="2.1", call_id="ui-blink-bad", timeout_ms=5000,
            args={
                "tool": "qa.verify",
                "artifact": "ui:xvfb:99:current",
                "expected": {"state": "window:9999999|screen:267ee0936cd8"},
                "observed": {},
                "evidence": ["instruction:Mở màn hình :99 và nhập thông tin hóa đơn"],
                "uncertain": [],
                "mode": "subset",
            },
        )
        res_bad = check(req_wrong_win, await qa.handle(req_wrong_win, Ctx()))
        self.assertEqual(res_bad.data["verdict"], "REPAIR", res_bad.data)

    def test_hybrid_citation_only_ignores_hint_entries_in_issues(self):
        profile = TaskProfile.parse("Mở màn hình :99 và bấm Lưu đáp án.")
        st = RunState(profile)
        st.record(
            "qa.verify",
            {"artifact": "ui:xvfb:99:current", "mode": "subset"},
            SimpleNamespace(success=True, data={
                "verdict": "BLOCKED",
                "issues": [
                    "uncertain: not an independent input (invalid='/tmp/ui_xvfb_1.png')",
                    "hint: for ui: targets pass mode='subset', expected={'state': 'window:1|screen:aaaa1111'}, observed={}",
                ],
            }),
        )
        self.assertEqual(st.citation_retries.get("ui:xvfb:99:current"), 1)
        self.assertEqual(st.repairs.get("ui:xvfb:99:current", 0), 0)

    async def test_qa_verify_invalid_path_on_pure_gui_hints_instruction_excerpt(self):
        from team_agent import qa

        class Ctx:
            sources = set()
            instruction = "Mở màn hình :99 và nhập thông tin hóa đơn rồi bấm Lưu đáp án."
            async def readback(self, target, timeout_ms):
                return {"state": "window:2097202|screen:f34b38d91d1b", "elements": []}

        req = Request(
            version="2.1", call_id="ui-ev-hint", timeout_ms=5000,
            args={
                "tool": "qa.verify",
                "artifact": "ui:xvfb:99:current",
                "expected": {"state": "window:2097202|screen:f34b38d91d1b"},
                "observed": {},
                "evidence": ["/tmp/ui_xvfb_1.png"],
                "uncertain": [],
                "mode": "subset",
            },
        )
        res = check(req, await qa.handle(req, Ctx()))
        self.assertEqual(res.data["verdict"], "BLOCKED", res.data)
        self.assertIn("instruction:", " ".join(res.data["issues"]))

if __name__ == "__main__":
    unittest.main()
