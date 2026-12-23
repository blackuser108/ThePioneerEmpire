"""Offline readback. Fake Harbor redirects the fixed output root to a fixture."""

import asyncio
import importlib.util
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

from tests.qa.test_qa import call


class Sandbox:
    def __init__(self, root):
        self.root = root
        self.commands = []
        self.inferences = 0

    async def exec(self, command, timeout_ms):
        self.commands.append(command)
        if command.startswith("test -f"):
            # The cited source exists when the fixture root holds it.
            target = command.split("'")[1]
            relative = target.removeprefix("/app/").removeprefix("tmp/")
            ok = (self.root / relative).is_file()
            return (0 if ok else 1), "", ""
        # No shell or model input is executed. Only the fixed QA helper is tested.
        args = shlex.split(command)
        assert args[:3] == ["python3", "-I", "-c"]
        assert len(args) == 6
        script = args[3].replace('"/app/output"', repr(str(self.root)))
        proc = await asyncio.to_thread(
            subprocess.run, [sys.executable, "-I", "-c", script, *args[4:]],
            capture_output=True, text=True, timeout=timeout_ms/1000)
        return proc.returncode, proc.stdout, proc.stderr

    async def infer(self, *args):
        self.inferences += 1
        return '{"n":1}'


class ReadbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.ctx = Sandbox(self.root)

    async def verify(self, path, expected, verdict, **kwargs):
        # Deliberately repeat expected as the claimed observation.
        res = await call("qa.verify", self.ctx, artifact=path,
                         expected=expected, observed=expected,
                         uncertain=[],
                         evidence=["instruction:From the task instruction"],
                         **kwargs)
        self.assertEqual(res.data["verdict"], verdict, res)
        self.assertEqual(self.ctx.inferences, 0)

    async def test_independent_file(self):
        path = self.root / "answer.json"
        path.write_text('{"n":2}', encoding="utf8")
        await self.verify("/app/output/answer.json", {"n":1}, "REPAIR")
        path.write_text('{"n":1}', encoding="utf8")
        await self.verify("/app/output/answer.json", {"n":1}, "PASS")
        self.assertEqual(len(self.ctx.commands), 2)

    async def test_infer_only_cannot_pass(self):
        self.ctx.exec = None
        await self.verify("answer.json", {"n": 1}, "BLOCKED")

    async def test_symlink_blocked(self):
        target = self.root / "real.json"
        target.write_text('{"n":1}', encoding="utf8")
        try:
            (self.root / "link.json").symlink_to(target)
        except OSError as exc:
            self.skipTest(f"No symlink support: {type(exc).__name__}")
        await self.verify("link.json", {"n": 1}, "BLOCKED")

    async def test_bad_input(self):
        for path in ("/etc/passwd", "../app/output/foo.json", "/app/output/../.session",
                     "/app/output/", "/app/output/secret.py", "ui:inaccessible"):
            await self.verify(path, {"n":1}, "BLOCKED")
        self.assertEqual(self.ctx.commands, [])

    async def test_wrong_json_shape_and_duplicates(self):
        path = self.root / "answer.json"
        for bad in ('{"n":1,"n":1}', '{"n":NaN}', '{"n":'):
            path.write_text(bad, encoding="utf8")
            await self.verify(path.name, {"n":1}, "BLOCKED")
        path.write_text('[{"n":1}]', encoding='utf8')
        await self.verify(path.name, {"value":[{"n":1}]}, "PASS")

    async def test_quoted_csv_and_duplicate_rows(self):
        path = self.root / "check's.csv"
        expected = {"header":["key","val"], "rows":[["a","002"],["b","1,2"]]}
        for suffix, verdict in [("", "PASS"), ('b,"1,2"\n',"REPAIR")]:
            path.write_text('key,val\na,002\nb,"1,2"\n'+suffix, encoding="utf8")
            await self.verify(path.name, expected, verdict)

    async def test_headerless_and_text(self):
        (self.root / "plain.csv").write_text('a,1\na,2\n', encoding='utf8')
        await self.verify("plain.csv", {"rows":[["a","1"],["a","2"]]}, "PASS")
        (self.root / "note.txt").write_bytes("Đã lưu\n".encode())
        await self.verify("note.txt", {"text":"Đã lưu\n"}, "PASS")

    @unittest.skipUnless(importlib.util.find_spec('openpyxl'), 'requires openpyxl in fixture')
    async def test_workbook(self):
        def write_workbook():
            from openpyxl import Workbook
            wb = Workbook()
            wb.active.append([True, 3, "01"])
            wb.create_sheet("B").append([42])
            wb.save(self.root / "out.xlsx")
            wb.close()

        await asyncio.to_thread(write_workbook)
        await self.verify("out.xlsx", {"sheets":{"Sheet":[[True, 3, "01"]], "B":[[42]]}}, "PASS")
        await self.verify("out.xlsx", {"sheets":{"Sheet":[[True, 3, "01"]]}}, "REPAIR")

    async def test_ui_readback_requires_hook(self):
        await self.verify("ui:record", {"state":"saved"}, "BLOCKED")
        async def observe(target, timeout_ms):
            self.assertEqual(target, "record")
            return {"state":"draft"}
        self.ctx.readback = observe
        await self.verify("ui:record", {"state":"saved"}, "REPAIR")

    async def test_failure_does_not_leak_stderr(self):
        async def broken(*args):
            raise RuntimeError("sensitive message")
        self.ctx.exec = broken
        res = await call("qa.verify", self.ctx, artifact="answer.json",
                         expected={"n":1}, observed={"n":1},
                         uncertain=[],
                         evidence=["instruction:From the task instruction"])
        self.assertEqual(res.data["verdict"], "BLOCKED")
        self.assertNotIn("sensitive message", str(res))
