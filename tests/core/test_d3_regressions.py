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


if __name__ == "__main__":
    unittest.main()
