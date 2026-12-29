import csv
import base64
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import zlib
from pathlib import Path

from team_agent import data
from team_agent.contracts import Request, check


class TaskContainerContext:
    def __init__(self, task_root):
        self.task_root = task_root

    async def exec(self, command, timeout_ms):
        parts = shlex.split(command)
        if len(parts) != 5 or parts[:3] != ["python3", "-I", "-c"]:
            raise AssertionError("unexpected task container command")
        match = re.search(r"b85decode\('([^']+)'\)", parts[3])
        if match is None:
            raise AssertionError("compressed worker source is missing")
        source = zlib.decompress(base64.b85decode(match.group(1))).decode("utf-8")
        root_assignment = '_FS_ROOT = Path("/")'
        if source.count(root_assignment) != 1:
            raise AssertionError("worker root assignment changed")
        source = source.replace(
            root_assignment,
            f"_FS_ROOT = Path({str(self.task_root)!r})",
            1,
        )
        packed = base64.b85encode(zlib.compress(source.encode("utf-8"), 9)).decode("ascii")
        bootstrap = parts[3].replace(match.group(1), packed)
        process = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", "-c", bootstrap, parts[4]],
            capture_output=True,
            encoding="utf-8",
            timeout=timeout_ms / 1000,
            check=False,
        )
        return process.returncode, process.stdout, process.stderr


class LostReplyContext(TaskContainerContext):
    async def exec(self, command, timeout_ms):
        await super().exec(command, timeout_ms)
        raise TimeoutError("simulated lost response")


class DataHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.task_root = self.root / "task"
        (self.task_root / "app" / "files").mkdir(parents=True)
        (self.task_root / "app" / "output").mkdir(parents=True)
        self.host_root = self.root / "host"
        host_output = self.host_root / "app" / "output"
        host_output.mkdir(parents=True)
        (host_output / "result.csv").write_text("host data\n", encoding="utf-8")
        self.ctx = TaskContainerContext(self.task_root)

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def call(self, tool, **args):
        req = Request(version="2.1", call_id="test", timeout_ms=5000,
                      args={"tool": tool, **args})
        return check(req, await data.handle(req, self.ctx))

    def write_csv(self, name, text):
        path = self.task_root / "app" / "files" / name
        path.write_text(text, encoding="utf-8", newline="")
        return f"/app/files/{name}"

    def write_workbook(self, name="two.xlsx"):
        path = self.task_root / "app" / "files" / name
        files = {
            "xl/workbook.xml": b"""<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="First" sheetId="1" r:id="rId1"/><sheet name="Keep" sheetId="2" r:id="rId2"/></sheets></workbook>""",
            "xl/_rels/workbook.xml.rels": b"""<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Target="worksheets/sheet2.xml"/></Relationships>""",
            "xl/worksheets/sheet1.xml": b"""<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" xmlns:x14ac="http://schemas.microsoft.com/office/spreadsheetml/2009/9/ac" mc:Ignorable="x14ac"><sheetData><row r="1" x14ac:dyDescent="0.25"><c r="A1" t="inlineStr"><is><t>item</t></is></c><c r="B1" t="inlineStr"><is><t>qty</t></is></c></row><row r="2"><c r="A2" t="inlineStr"><is><t>apple</t></is></c><c r="B2"><v>1</v></c></row></sheetData></worksheet>""",
            "xl/worksheets/sheet2.xml": b"""<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>preserve</t></is></c></row></sheetData></worksheet>""",
        }
        with zipfile.ZipFile(path, "w") as archive:
            for member, content in files.items():
                archive.writestr(member, content)
        return path

    async def test_inspect_csv_caps_sample_and_keeps_duplicate_rows(self):
        path = self.write_csv("records.csv", "id,value\n1,a\n1,a\n2,b\n3,c\n4,d\n5,e\n")
        result = await self.call("data.inspect", path=path)
        self.assertTrue(result.success)
        self.assertIn("rows=6", result.data["summary"])
        self.assertEqual(len(result.data["sample"]), 5)
        self.assertEqual(result.data["sample"][0], ["1", "a"])
        self.assertEqual(result.data["sample"][1], ["1", "a"])

    async def test_no_runtime_read_of_host_worker_source(self):
        path = self.write_csv("table.csv", "x\n1\n")
        with patch.object(Path, "read_text", side_effect=AssertionError("host read")):
            response = await self.call("data.inspect", path=path)
        self.assertTrue(response.success, response.error)

    async def test_transform_workbook_csv_and_logs(self):
        self.write_workbook()
        path = self.write_csv("cost.csv", "item,cost\napple,25\n")
        log = self.write_csv("service.log", "online\noffline\n")
        code = (
            'prices = {row[0]: int(row[1]) for row in inputs[0]["rows"]}\n'
            'rows = inputs[1]["First"][1:]\n'
            'total = sum(prices[name] * qty for name, qty in rows)\n'
            'result = [total, inputs[2].splitlines(), values["agent"]]'
        )
        response = await self.call(
            "data.run", engine="python", task="total and log", inputs=[path, "/app/files/two.xlsx", log],
            params={"operation": "transform", "code": code, "values": {"agent": "test"}})
        self.assertTrue(response.success, response.error)
        self.assertEqual(response.data["result"]["value"], [25, ["online", "offline"], "test"])

    async def test_rejects_private_paths_and_unsafe_transforms(self):
        for path in ["/app/.session", "/app/grader/x", "/app/tests/run.py", "/app/.gui_token"]:
            fixture = self.task_root / path.lstrip("/")
            fixture.parent.mkdir(parents=True, exist_ok=True)
            fixture.write_text("fixture", encoding="utf-8")
            response = await self.call("data.run", engine="linux", task="reject", inputs=[path],
                                       params={"operation": "stat"})
            self.assertEqual(response.error.code, "INVALID_INPUT")
        for code in ["import os", "result = inputs.__class__", "result = open('x')", "result = eval('1')"]:
            response = await self.call("data.run", engine="python", task="reject", inputs=[],
                                       params={"operation": "transform", "code": code})
            self.assertEqual(response.error.code, "INVALID_INPUT")

    async def test_nested_credentials_excluded_across_tools(self):
        root = self.task_root / "app/files/nested"
        root.mkdir()
        for name in (".env.team", "API-KEYS.json", ".gui_token", ".session"):
            (root / name).write_text("{}", encoding="utf-8")
        listed = await self.call("data.run", engine="linux", task="list", inputs=["/app/files/nested"],
                                 params={"operation": "list"})
        self.assertEqual(listed.data["result"]["entries"], [])
        for name in (".env.team", "API-KEYS.json", ".gui_token", ".session"):
            result = await self.call("data.run", engine="python", task="read",
                                     inputs=["/app/files/nested/" + name],
                                     params={"operation": "transform", "code": "result = inputs"})
            self.assertEqual(result.error.code, "INVALID_INPUT")

    async def test_headerless_csv_and_copy_in_output(self):
        response = await self.call("data.write", path="/app/output/raw.csv",
                                   content={"header": [], "rows": [[1, 2], [3, 4]]})
        self.assertTrue(response.success, response.error)
        response = await self.call("data.write", path="/app/output/nested/raw.csv",
                                   source="/app/output/raw.csv", content={"operation": "copy"})
        self.assertTrue(response.success, response.error)
        self.assertEqual((self.task_root / "app/output/nested/raw.csv").read_bytes(), b"1,2\n3,4\n")

    async def test_sql_join_and_sparse_excel(self):
        first = self.write_csv("names.csv", "name,id\nA,1\nB,2\n")
        second = self.write_csv("scores.csv", "id,score\n2,100\n")
        joined = await self.call("data.run", engine="sql", task="join", inputs=[first, second],
                                 params={"query": "SELECT name, score FROM data JOIN data2 USING(id)"})
        self.assertTrue(joined.success, joined.error)
        self.assertEqual(joined.data["result"]["rows"], [["B", "100"]])

        self.write_workbook()
        target = "/app/output/result.xlsx"
        edited = await self.call("data.write", path=target, source="/app/files/two.xlsx",
                                 content={"cells": [{"sheet": "First", "address": "C5", "value": 9}]})
        self.assertTrue(edited.success, edited.error)
        read = await self.call("data.run", engine="excel", task="read", inputs=[target], params={})
        self.assertTrue(read.success, read.error)
        rows = read.data["result"]["sheets"]["First"]["rows"]
        self.assertEqual(rows[2:], [[], [], [None, None, 9]])

    async def test_rejects_path_traversal_and_bad_csv_shape(self):
        traversal = await self.call("data.inspect", path="/app/files/../../outside.csv")
        self.assertEqual(traversal.error.code, "INVALID_INPUT")
        path = self.write_csv("bad.csv", "id,value\n1\n")
        malformed = await self.call("data.inspect", path=path)
        self.assertEqual(malformed.error.code, "INVALID_INPUT")

    async def test_rejects_symlink_escapes(self):
        outside = self.task_root / "outside"
        outside.mkdir()
        escaped = outside / "secret.csv"
        escaped.write_text("secret\nvalue\n", encoding="utf-8")
        def link_directory(source, destination):
            try:
                os.symlink(source, destination, target_is_directory=True)
            except (OSError, NotImplementedError):
                if sys.platform != "win32":
                    raise
                # Windows without Developer Mode still permits directory junctions.
                from _winapi import CreateJunction
                CreateJunction(str(source), str(destination))

        link_directory(outside, self.task_root / "app" / "files" / "alias")
        result = await self.call("data.inspect", path="/app/files/alias/secret.csv")
        self.assertEqual(result.error.code, "INVALID_INPUT")
        output = self.task_root / "app" / "output"
        output.rename(self.task_root / "app" / "output-real")
        link_directory(outside, output)
        result = await self.call(
            "data.write", path="/app/output/result.csv",
            content={"header": ["value"], "rows": [["unsafe"]]},
        )
        self.assertEqual(result.error.code, "INVALID_INPUT")
        self.assertFalse((outside / "result.csv").exists())

    async def test_csv_write_reads_back_exact_order_and_duplicates(self):
        result = await self.call(
            "data.write", path="/app/output/result.csv",
            content={"header": ["id", "value"], "rows": [[1, "a"], [1, "a"]]},
        )
        self.assertTrue(result.success)
        with (self.task_root / "app" / "output" / "result.csv").open(
                encoding="utf-8", newline="") as stream:
            self.assertEqual(list(csv.reader(stream)), [["id", "value"], ["1", "a"], ["1", "a"]])
        self.assertEqual(
            (self.host_root / "app" / "output" / "result.csv").read_text(encoding="utf-8"),
            "host data\n",
        )

    async def test_missing_container_fails_closed(self):
        req = Request(version="2.1", call_id="missing", timeout_ms=5000,
                      args={"tool": "data.inspect", "path": "/app/files/missing.csv"})
        result = await data.handle(req, None)
        self.assertEqual(result.error.code, "UNAVAILABLE")

    async def test_lost_write_reply_returns_unknown_effect(self):
        req = Request(
            version="2.1",
            call_id="lost",
            timeout_ms=5000,
            args={"tool": "data.write", "path": "/app/output/result.csv",
                  "content": {"header": ["id"], "rows": [[1]]}},
        )
        result = await data.handle(req, LostReplyContext(self.task_root))
        self.assertEqual(result.error.code, "UNKNOWN_EFFECT")
        self.assertFalse(result.error.retryable)
        self.assertTrue((self.task_root / "app" / "output" / "result.csv").exists())

    async def test_xlsx_edit_preserves_other_sheet_and_verifies_output(self):
        source = self.write_workbook()
        before = zipfile.ZipFile(source).read("xl/worksheets/sheet2.xml")
        result = await self.call(
            "data.write", path="/app/output/result.xlsx", source="/app/files/two.xlsx",
            content={"cells": [{"sheet": "First", "address": "B2", "value": 7}]},
        )
        self.assertTrue(result.success, result.error)
        output = self.task_root / "app" / "output" / "result.xlsx"
        with zipfile.ZipFile(output) as archive:
            self.assertEqual(archive.read("xl/worksheets/sheet2.xml"), before)
            updated_sheet = archive.read("xl/worksheets/sheet1.xml")
            self.assertIn(b'xmlns:x14ac="http://schemas.microsoft.com/office/spreadsheetml/2009/9/ac"', updated_sheet)
            self.assertIn(b'mc:Ignorable="x14ac"', updated_sheet)
        inspected = await self.call("data.inspect", path="/app/output/result.xlsx")
        self.assertTrue(inspected.success, inspected.error)
        self.assertEqual(inspected.data["sample"][1], ["apple", 7])

    async def test_rejects_zip_traversal_in_workbook(self):
        path = self.task_root / "app" / "files" / "unsafe.xlsx"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("../escape.txt", "not extracted")
        result = await self.call("data.inspect", path="/app/files/unsafe.xlsx")
        self.assertEqual(result.error.code, "INVALID_INPUT")

    async def test_sql_allows_select_but_blocks_mutations(self):
        path = self.write_csv("data.csv", "name,qty\napple,2\npear,3\n")
        query = await self.call(
            "data.run", engine="sql", task="select rows", inputs=[path],
            params={"query": "SELECT name, qty FROM data WHERE qty > '2'"},
        )
        self.assertTrue(query.success, query.error)
        self.assertEqual(query.data["result"]["rows"], [["pear", "3"]])
        blocked = await self.call(
            "data.run", engine="sql", task="delete rows", inputs=[path],
            params={"query": "DELETE FROM data"},
        )
        self.assertFalse(blocked.success)
        self.assertEqual(blocked.error.code, "INVALID_INPUT")

    async def test_python_sum_and_linux_read_only_operations(self):
        summed = await self.call(
            "data.run", engine="python", task="sum", inputs=[], params={"items": [1, 2]},
        )
        self.assertEqual(summed.data["result"], {"sum": 3})
        path = self.write_csv("data.csv", "name\napple\n")
        listed = await self.call(
            "data.run", engine="linux", task="list", inputs=["/app/files"],
            params={"operation": "list"},
        )
        self.assertTrue(listed.success, listed.error)
        self.assertIn({"name": "data.csv", "directory": False}, listed.data["result"]["entries"])
        forbidden = await self.call(
            "data.run", engine="linux", task="shell", inputs=[path],
            params={"operation": "shell", "command": "whoami"},
        )
        self.assertEqual(forbidden.error.code, "INVALID_INPUT")



    async def test_xlsx_read_lists_sheet_names_first_and_reads_web_att_csv(self):
        self.write_workbook()
        r_py = await self.call(
            "data.run", engine="python", task="read workbook",
            inputs=["/app/files/two.xlsx"], params={"operation": "read"},
        )
        self.assertTrue(r_py.success, r_py.error)
        res_py = r_py.data["result"]
        self.assertEqual(list(res_py.keys())[0], "sheet_names")
        self.assertEqual(res_py["sheet_names"], ["First", "Keep"])
        self.assertEqual(res_py["sheet_row_counts"], {"First": 2, "Keep": 1})

        r_xl = await self.call(
            "data.run", engine="excel", task="read workbook",
            inputs=["/app/files/two.xlsx"], params={"operation": "read"},
        )
        self.assertTrue(r_xl.success, r_xl.error)
        self.assertEqual(list(r_xl.data["result"].keys())[0], "sheet_names")
        self.assertEqual(r_xl.data["result"]["sheet_names"], ["First", "Keep"])

        # Web-downloaded CSV attachment in /tmp/web_att_*.csv must work with operation=read
        tmp_dir = self.task_root / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        (tmp_dir / "web_att_deadbeef1234.csv").write_text("sku,qty\nA,5\n", encoding="utf-8")
        r_att = await self.call(
            "data.run", engine="python", task="read att",
            inputs=["/tmp/web_att_deadbeef1234.csv"], params={"operation": "read"},
        )
        self.assertTrue(r_att.success, r_att.error)
        self.assertEqual(r_att.data["result"]["header"], ["sku", "qty"])
        self.assertEqual(r_att.data["result"]["rows"], [["A", "5"]])


    async def test_list_files_missing_optional_dir_returns_empty_and_urllib_parse_and_read_file_hint(self):
        self.write_csv("a.csv", "k,v\n1,2\n")
        r = await self.call(
            "data.run", engine="python", task="scan", inputs=["/app/files/a.csv"],
            params={"operation": "transform", "code": (
                "import urllib.parse\n"
                "result = {'files': list_files('/app/files/'), 'missing': list_files('/app/chia_se/'), "
                "'q': urllib.parse.quote('a b.pdf')}"
            )},
        )
        self.assertTrue(r.success, r.error)
        self.assertEqual(r.data["result"]["value"]["missing"], [])
        self.assertEqual(r.data["result"]["value"]["q"], "a%20b.pdf")

        # Calling read_file(inputs[0]) on already-parsed dict gives clear hint
        bad = await self.call(
            "data.run", engine="python", task="bad read_file", inputs=["/app/files/a.csv"],
            params={"operation": "transform", "code": "result = read_file(inputs[0])"},
        )
        self.assertFalse(bad.success)
        self.assertIn("ALREADY parsed", bad.error.message)


    async def test_transform_str_get_hint_for_dict_api_iteration(self):
        bad = await self.call(
            "data.run", engine="python", task="iter dict", inputs=[],
            params={"operation": "transform", "code": "d = {'items': [{'id': 1}]}\nresult = [x.get('id') for x in d]"},
        )
        self.assertFalse(bad.success)
        self.assertIn("data['items']", bad.error.message)

if __name__ == "__main__":
    unittest.main()
