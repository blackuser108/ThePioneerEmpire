"""Tests for modular 4-block prompts and 2-tier + force compaction."""
import json
import unittest

from team_agent.core.hybrid import RunState, TaskProfile
from team_agent.core.prompts import build_system_prompt


class PromptsAndCompactionTests(unittest.TestCase):
    def test_pure_file_prompt_excludes_gui_and_web_rules(self):
        prof = TaskProfile.parse("Đọc /app/files/data.csv và ghi /app/output/answer.json")
        prompt = build_system_prompt(prof)
        self.assertIn("data_write", prompt)
        self.assertIn("data_run", prompt)
        self.assertIn("doc_extract", prompt)
        self.assertIn("qa_verify", prompt)
        self.assertNotIn("Tkinter", prompt)
        self.assertNotIn("ctrl+w", prompt)
        self.assertNotIn("response_forms", prompt)
        self.assertNotIn("web_get", prompt)
        self.assertLess(len(prompt), 5000)

    def test_hybrid_gui_pdf_excel_keeps_doc_data_write_and_forbids_web_get(self):
        prof = TaskProfile.parse(
            "Mở gui.local đọc quy chế PDF và tính Excel /app/files/orders.xlsx, ghi /app/output/answer.json"
        )
        prompt = build_system_prompt(prof)
        self.assertIn("doc_extract", prompt)
        self.assertIn("data_write", prompt)
        self.assertIn("data_run", prompt)
        self.assertIn("Tkinter", prompt)
        self.assertIn("NEVER call web_get/web_download", prompt)
        self.assertNotIn("response_forms", prompt)

    def test_web_channel_includes_http_rules_without_gui_rules(self):
        prof = TaskProfile.parse("Tra cứu http://shop.local:8080/ và ghi /app/output/answer.json")
        prompt = build_system_prompt(prof)
        self.assertIn("web_get", prompt)
        self.assertIn("response_forms", prompt)
        self.assertNotIn("Tkinter", prompt)
        self.assertNotIn("ctrl+w", prompt)

    def test_pure_gui_forbid_files_keeps_gui_and_core(self):
        prof = TaskProfile.parse("Trên gui.local duyệt đơn; không cần ghi /app/output/")
        prompt = build_system_prompt(prof)
        self.assertIn("Tkinter", prompt)
        self.assertIn("qa_verify", prompt)
        self.assertIn("NEVER call web_get/web_download", prompt)

    def test_compact_preserves_10kb_script_normal_and_shrinks_40_turns_no_orphan_tool(self):
        prof = TaskProfile.parse("Xử lý tại http://shop.local:8080/ và ghi /app/output/answer.json")
        st = RunState(prof)
        script_10k = "API_PATHS: []\n" + ("a" * 10_000) + "\nEND_ENDPOINT"
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "s0", "type": "function", "function": {"name": "ui_observe", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "s0", "content": json.dumps({
                "success": True, "data": {"state": "script:/assets/app.js", "elements": [], "text": script_10k}
            })},
        ]
        # Normal compaction keeps 10KB script intact
        normal = st.compact(msgs + [{"role": "assistant", "content": f"ok {i}"} for i in range(6)])
        self.assertIn("END_ENDPOINT", normal[3]["content"])

        # 40 turns of heavy HTML/JSON -> compact keeps under 20k est tokens & no orphan tool msgs
        heavy = [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}]
        for i in range(40):
            tid = f"c{i}"
            heavy.append({"role": "assistant", "content": None, "tool_calls": [
                {"id": tid, "type": "function", "function": {"name": "ui_observe", "arguments": "{}"}}
            ]})
            heavy.append({"role": "tool", "tool_call_id": tid, "content": json.dumps({
                "success": True, "data": {"state": f"/page/{i}", "elements": [{"id": str(j)} for j in range(20)], "text": "H" * 6000}
            })})
        compacted = st.compact(heavy)
        est = sum(len(json.dumps(m).encode("utf-8")) // 3 for m in compacted)
        self.assertLess(est, 20_000)
        self._assert_no_orphan_tools(compacted)

    def test_force_compact_reduces_below_18k_and_preserves_tool_pairs(self):
        prof = TaskProfile.parse("Đọc PDF và http://shop.local:8080/ ghi /app/output/answer.json")
        st = RunState(prof)
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}]
        for i in range(20):
            tid = f"f{i}"
            msgs.append({"role": "assistant", "content": None, "tool_calls": [
                {"id": tid, "type": "function", "function": {"name": "doc_extract", "arguments": "{}"}}
            ]})
            msgs.append({"role": "tool", "tool_call_id": tid, "content": json.dumps({
                "success": True, "data": {"values": {"text": "V" * 14_000}, "uncertain": []}
            })})
        forced = st.compact(msgs, force=True)
        est = sum(len(json.dumps(m).encode("utf-8")) // 3 for m in forced)
        self.assertLessEqual(est, 18_000)
        self._assert_no_orphan_tools(forced)

    def test_pure_file_includes_excel_sql_linux_operations(self):
        prof = TaskProfile.parse("Đọc /app/files/data.xlsx và ghi /app/output/answer.json")
        prompt = build_system_prompt(prof)
        for token in ("Excel", "SQL", "linux", "recursive", "sha256", "tar_list"):
            self.assertIn(token, prompt)

    def test_pure_gui_includes_target_syntax_and_ui_qa_verify(self):
        prof = TaskProfile.parse("Trên gui.local duyệt đơn; không cần ghi /app/output/")
        prompt = build_system_prompt(prof)
        self.assertIn("gui.local:desktop", prompt)
        self.assertIn("xvfb:99:current", prompt)
        self.assertIn('artifact="ui:<target>"', prompt)
        self.assertIn('mode="subset"', prompt)

    def test_compact_trims_many_elements_even_when_html_text_is_short(self):
        prof = TaskProfile.parse("Xử lý tại http://shop.local:8080/ và ghi /app/output/answer.json")
        st = RunState(prof)
        many_elements = [{"id": f"btn-{i}", "role": "button", "text": f"Item {i}"} for i in range(50)]
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "h0", "type": "function", "function": {"name": "ui_observe", "arguments": "{}"}}
            ]},
            {"role": "tool", "tool_call_id": "h0", "content": json.dumps({
                "success": True,
                "data": {"state": "/orders", "elements": many_elements, "text": "Short page"},
            })},
        ] + [{"role": "assistant", "content": f"step {i}"} for i in range(6)]
        compacted = st.compact(msgs)
        data = json.loads(compacted[3]["content"])["data"]
        self.assertLessEqual(len(data["elements"]), 6)

    def test_hard_trim_pins_early_doc_and_script_digests(self):
        prof = TaskProfile.parse("Xử lý tại http://shop.local:8080/ và ghi /app/output/answer.json")
        st = RunState(prof)
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "d0", "type": "function", "function": {"name": "doc_extract", "arguments": "{}"}}
            ]},
            {"role": "tool", "tool_call_id": "d0", "content": json.dumps({
                "success": True, "data": {"values": {"text": "RULE_MARKER_991 " + ("r" * 2000)}, "uncertain": []}
            })},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "s0", "type": "function", "function": {"name": "ui_observe", "arguments": "{}"}}
            ]},
            {"role": "tool", "tool_call_id": "s0", "content": json.dumps({
                "success": True, "data": {"state": "script:/assets/app.js", "elements": [], "text": "POST /api/v1/prices " + ("a" * 2000)}
            })},
        ]
        # Force hard-trim by adding 40 heavy turns
        for i in range(40):
            tid = f"h{i}"
            msgs.append({"role": "assistant", "content": None, "tool_calls": [
                {"id": tid, "type": "function", "function": {"name": "data_run", "arguments": "{}"}}
            ]})
            msgs.append({"role": "tool", "tool_call_id": tid, "content": json.dumps({
                "success": True, "data": {"result": {"blob": "Z" * 8000}}
            })})
        trimmed = st.compact(msgs, force=True)
        note_text = trimmed[2]["content"]
        self.assertIn("RULE_MARKER_991", note_text)
        self.assertIn("POST /api/v1/prices", note_text)
        self._assert_no_orphan_tools(trimmed)

    def _assert_no_orphan_tools(self, msgs):
        seen_ids = set()
        for m in msgs:
            if m.get("role") == "assistant":
                for tc in m.get("tool_calls") or []:
                    seen_ids.add(tc["id"])
            elif m.get("role") == "tool":
                self.assertIn(m["tool_call_id"], seen_ids)


    def test_xlsx_readback_supports_header_rows_for_single_sheet_exact_compare(self):
        import asyncio
        from types import SimpleNamespace
        from team_agent.contracts import Verify
        from team_agent.qa.readback import re_read

        class FakeCtx:
            copies = {}
            async def exec(self, command, timeout_ms):
                return 0, json.dumps({"sheets": {"Bảng lương": [["Mã NV", "Lương"], ["NV1", 100]]}}), ""

        req = Verify(
            tool="qa.verify",
            artifact="/app/output/bang_luong.xlsx",
            expected={"header": ["Mã NV", "Lương"], "rows": [["NV1", 100]]},
            observed={},
            evidence=["/app/files/cham_cong.xlsx"],
            uncertain=[],
        )
        note = asyncio.run(re_read(req, FakeCtx(), 5000))
        self.assertIsNone(note)
        self.assertEqual(req.observed, {"header": ["Mã NV", "Lương"], "rows": [["NV1", 100]]})
        from team_agent.data.validation import compare
        self.assertEqual(compare(req), ("PASS", []))

        bad = Verify(
            tool="qa.verify",
            artifact="/app/output/bang_luong.xlsx",
            expected={"header": ["Mã NV", "Lương"], "rows": [["NV1", 999]]},
            observed={},
            evidence=["/app/files/cham_cong.xlsx"],
            uncertain=[],
        )
        self.assertIsNone(asyncio.run(re_read(bad, FakeCtx(), 5000)))
        self.assertEqual(compare(bad), ("REPAIR", ["mismatch: rows"]))


    def test_qa_verify_prioritizes_app_source_paths_over_instruction_excerpt(self):
        prof = TaskProfile.parse("Đọc /app/files/data.csv và ghi /app/output/answer.json")
        prompt = build_system_prompt(prof)
        idx_app = prompt.find('"/app/..."')
        idx_inst = prompt.find("instruction:<exact verbatim substring")
        self.assertGreater(idx_app, 0)
        self.assertGreater(idx_inst, idx_app)

    def test_compact_is_idempotent_no_recursive_summary_blowup(self):
        prof = TaskProfile.parse("Xử lý tại http://shop.local:8080/ và ghi /app/output/answer.json")
        st = RunState(prof)
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}]
        for i in range(12):
            tid_r = f"r{i}"
            msgs.append({"role": "assistant", "content": None, "tool_calls": [
                {"id": tid_r, "type": "function", "function": {"name": "data_run", "arguments": "{}"}}
            ]})
            msgs.append({"role": "tool", "tool_call_id": tid_r, "content": json.dumps({
                "success": True, "data": {"result": {"items": [f"item-{j}-\"quoted\"" for j in range(120)]}}
            })})
            tid_a = f"a{i}"
            msgs.append({"role": "assistant", "content": None, "tool_calls": [
                {"id": tid_a, "type": "function", "function": {"name": "ui_act", "arguments": "{}"}}
            ]})
            msgs.append({"role": "tool", "tool_call_id": tid_a, "content": json.dumps({
                "success": True, "data": {"verified": True, "payload": {"rows": [f"row-{j}-\"q\"" for j in range(120)]}}
            })})
        cur = msgs
        for _ in range(8):
            cur = st.compact(cur)
        once = st.compact(cur)
        self.assertEqual(once, cur)
        for idx, m in enumerate(cur):
            if m.get("role") == "tool":
                self.assertNotIn(r'{\"summary\":', m["content"])
                self.assertNotIn(r'{\"result_summary\":', m["content"])
                if idx < len(cur) - 10:
                    self.assertLess(len(m["content"]), 2400)
        self._assert_no_orphan_tools(cur)

    def test_compact_trims_older_assistant_visual_notes_preserving_tool_calls(self):
        prof = TaskProfile.parse("Trên gui.local duyệt đơn; không cần ghi /app/output/")
        st = RunState(prof)
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}]
        for i in range(24):
            tid = f"g{i}"
            msgs.append({
                "role": "assistant",
                "content": f"Step {i}\n[Visual notes] " + ("N" * 950),
                "tool_calls": [{"id": tid, "type": "function", "function": {"name": "ui_act", "arguments": '{"action":"click"}'}}],
            })
            msgs.append({"role": "tool", "tool_call_id": tid, "content": json.dumps({
                "success": True, "data": {"verified": True, "state": f"gui.local|screen:{i}", "text": "T" * 1800}
            })})
        compacted = st.compact(msgs)
        # Early assistant visual note should be trimmed while preserving tool_calls; last assistant kept verbatim.
        self.assertLess(len(compacted[2]["content"]), 900)
        self.assertEqual(compacted[2]["tool_calls"][0]["id"], "g0")
        self.assertIn("N" * 800, compacted[-2]["content"])
        self._assert_no_orphan_tools(compacted)


    def test_compact_preserves_14kb_spa_script_blueprint_and_web_prompt_mentions_pagination_loop(self):
        prof = TaskProfile.parse("Tra cứu http://shop.local:8080/ và ghi /app/output/answer.json")
        prompt = build_system_prompt(prof)
        self.assertIn("nextOffset", prompt)
        self.assertIn('"requests":[', prompt)
        self.assertIn("cancel/re-submit", prompt)
        st = RunState(prof)
        script_14k = "API_PATHS: []\n" + ("x" * 13_600) + "\nTAIL_PRICE_ENDPOINT"
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "s0", "type": "function", "function": {"name": "ui_observe", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "s0", "content": json.dumps({
                "success": True, "data": {"state": "script:/assets/app.js", "elements": [], "text": script_14k}
            })},
        ] + [{"role": "assistant", "content": f"step {i}"} for i in range(6)]
        normal = st.compact(msgs)
        self.assertIn("TAIL_PRICE_ENDPOINT", normal[3]["content"])

    def test_qa_verify_xlsx_mismatch_sheets_returns_subset_and_first_row_diff_hint(self):
        import asyncio
        from team_agent.contracts import Request, Verify
        from team_agent.qa import handle as qa_handle
        class FakeCtx:
            sources = {"/app/files/data.xlsx"}
            copies = {}
            async def exec(self, cmd, timeout_ms):
                if cmd.startswith("test -f"):
                    return 0, "", ""
                return 0, json.dumps({"sheets": {"S1": [["A"], [1]], "S2": [["B"], [2]]}}), ""
        req1 = Request(version="2.1", call_id="x1", timeout_ms=5000, args=Verify(
            tool="qa.verify", artifact="/app/output/data.xlsx",
            expected={"sheets": {"S1": [["A"], [1]]}}, observed={},
            evidence=["/app/files/data.xlsx"], uncertain=[], mode="exact",
        ))
        r1 = asyncio.run(qa_handle(req1, FakeCtx()))
        self.assertEqual(r1.data["verdict"], "REPAIR")
        self.assertIn("mode='subset'", " ".join(r1.data["issues"]))

        req2 = Request(version="2.1", call_id="x2", timeout_ms=5000, args=Verify(
            tool="qa.verify", artifact="/app/output/data.xlsx",
            expected={"sheets": {"S1": [["A"], [1]]}}, observed={},
            evidence=["/app/files/data.xlsx"], uncertain=[], mode="subset",
        ))
        r2 = asyncio.run(qa_handle(req2, FakeCtx()))
        self.assertEqual(r2.data["verdict"], "PASS")

        req3 = Request(version="2.1", call_id="x3", timeout_ms=5000, args=Verify(
            tool="qa.verify", artifact="/app/output/data.xlsx",
            expected={"sheets": {"S1": [["A"]], "S2": [["B"], [2]]}}, observed={},
            evidence=["/app/files/data.xlsx"], uncertain=[], mode="exact",
        ))
        r3 = asyncio.run(qa_handle(req3, FakeCtx()))
        self.assertEqual(r3.data["verdict"], "REPAIR")
        self.assertIn("mode='subset'", " ".join(r3.data["issues"]))

    def test_xlsx_readback_verifies_sparse_cells_independently(self):
        import asyncio
        from team_agent.contracts import Request, Verify
        from team_agent.qa import handle as qa_handle
        class FakeCtx:
            sources = {"/app/files/data.xlsx"}
            copies = {}
            async def exec(self, cmd, timeout_ms):
                if cmd.startswith("test -f"):
                    return 0, "", ""
                return 0, json.dumps({"sheets": {"Doanh thu": [["A", "B"], ["CN01", 100], ["CN02", 250]]}}), ""
        req_ok = Request(version="2.1", call_id="c-ok", timeout_ms=5000, args=Verify(
            tool="qa.verify", artifact="/app/output/data.xlsx",
            expected={"cells": [{"sheet": "Doanh thu", "address": "B2", "value": 100}, {"sheet": "Doanh thu", "address": "B3", "value": 250}]},
            observed={}, evidence=["/app/files/data.xlsx"], uncertain=[],
        ))
        r_ok = asyncio.run(qa_handle(req_ok, FakeCtx()))
        self.assertEqual(r_ok.data["verdict"], "PASS")

        req_bad = Request(version="2.1", call_id="c-bad", timeout_ms=5000, args=Verify(
            tool="qa.verify", artifact="/app/output/data.xlsx",
            expected={"cells": [{"sheet": "Doanh thu", "address": "B3", "value": 999}]},
            observed={}, evidence=["/app/files/data.xlsx"], uncertain=[],
        ))
        r_bad = asyncio.run(qa_handle(req_bad, FakeCtx()))
        self.assertEqual(r_bad.data["verdict"], "REPAIR")

    def test_csv_readback_accepts_numeric_expected_cells_matching_csv_strings(self):
        import asyncio
        from team_agent.contracts import Request, Verify
        from team_agent.qa import handle as qa_handle
        class FakeCtx:
            sources = {"/app/files/in.xlsx"}
            copies = {}
            async def exec(self, cmd, timeout_ms):
                if cmd.startswith("test -f"):
                    return 0, "", ""
                return 0, json.dumps({"header": ["Ma", "So tien"], "rows": [["DN01", "0"], ["DN02", "55000000"]]}), ""
        req_ok = Request(version="2.1", call_id="csv-ok", timeout_ms=5000, args=Verify(
            tool="qa.verify", artifact="/app/output/ket_qua.csv",
            expected={"header": ["Ma", "So tien"], "rows": [["DN01", 0], ["DN02", 55000000]]},
            observed={}, evidence=["/app/files/in.xlsx"], uncertain=[],
        ))
        self.assertEqual(asyncio.run(qa_handle(req_ok, FakeCtx())).data["verdict"], "PASS")
        req_bad = Request(version="2.1", call_id="csv-bad", timeout_ms=5000, args=Verify(
            tool="qa.verify", artifact="/app/output/ket_qua.csv",
            expected={"header": ["Ma", "So tien"], "rows": [["DN01", 1], ["DN02", 55000000]]},
            observed={}, evidence=["/app/files/in.xlsx"], uncertain=[],
        ))
        self.assertEqual(asyncio.run(qa_handle(req_bad, FakeCtx())).data["verdict"], "REPAIR")

    def test_gui_desktop_prompt_requires_visual_save_confirmation_before_qa_verify(self):
        profile = TaskProfile.parse("Mở ứng dụng trên màn hình :99, điền form và bấm Lưu đáp án.")
        prompt = build_system_prompt(profile)
        self.assertIn("Đã lưu", prompt)
        self.assertIn("visually verify on the latest screenshot", prompt)

if __name__ == "__main__":
    unittest.main()
