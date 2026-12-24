"""Synthetic fixtures only. No remote calls or local copies of task inputs."""
import importlib.util
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

from team_agent.contracts import Request, check
from team_agent.doc import handle
from team_agent.doc.reader import READER


def request(path="/app/files/a.pdf", pages=None, fields=None):
    return Request(version="2.1", call_id="doc", timeout_ms=30000, args={
        "tool": "doc.extract", "path": path, "pages": pages,
        "fields": fields or ["total", "date"]})


class Fake:
    def __init__(self, pages, *replies):
        self.pages = pages
        self.replies = iter(replies)
        self.commands = []
        self.calls = []

    async def exec(self, command, timeout_ms):
        self.commands.append(command)
        if command.startswith("rm "):
            return 0, "", ""
        _, _, _, script, params = shlex.split(command)
        assert script == READER
        self.args = json.loads(params)
        return 0, json.dumps({"pages": self.pages}), "fake private stderr"

    async def infer(self, prompt, images, timeout_ms):
        self.calls.append((prompt, images, timeout_ms))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply


class DocumentTests(unittest.IsolatedAsyncioTestCase):
    async def test_selected_text_and_uncited_field(self):
        req = request("/app/files/q' uote.pdf", [3])
        ctx = Fake([[3, "Total: 100", False]], json.dumps({"fields": {
            "total": {"value": 100, "page": 3, "region": "footer"},
            "date": {"value": "1/1", "page": 2, "region": "header"}}}))
        res = check(req, await handle(req, ctx))
        self.assertEqual(res.data, {"values": {"total": 100, "date": None}, "uncertain": ["date"]})
        self.assertIn("footer", str(res.evidence))
        self.assertNotIn("private stderr", str(res))
        self.assertEqual(ctx.args[:2], [req.args.path, [3]])
        self.assertEqual(ctx.calls[0][1], [])
        self.assertIn("Total: 100", ctx.calls[0][0])

    async def test_blurred_rotated_screenshot(self):
        req = request("/tmp/rotated.png")
        ctx = Fake([[1, "", True]], json.dumps({"fields": {
            "total": {"value": 17, "page": 1, "region": "bottom", "uncertain": True,
                      "reason": "1/7 ambiguous, token=notasecret"}}}))
        res = check(req, await handle(req, ctx))
        self.assertEqual(res.data["uncertain"], ["total", "date"])
        self.assertNotIn("notasecret", str(res.evidence))
        self.assertEqual(ctx.calls[0][1], [req.args.path])
        self.assertIn("rotated", ctx.calls[0][0])
        self.assertEqual(len(ctx.commands), 1)

    async def test_multiple_scans_and_cleanup(self):
        ctx = Fake([[1, "", True], [2, "", True]], "hello", "Total: 7",
                   '{"fields":{"total":{"value":7,"page":2,"region":"row-1"}}}')
        req = request()
        res = check(req, await handle(req, ctx))
        self.assertEqual(res.data["values"]["total"], 7)
        self.assertEqual([ims for _, ims, _ in ctx.calls],
                         [[ctx.args[2] + "/1.png"], [ctx.args[2] + "/2.png"], []])
        self.assertIn("Total: 7", ctx.calls[-1][0])
        self.assertIn(ctx.args[2], ctx.commands[-1])
        self.assertNotIn(req.args.path, ctx.commands[-1])

    async def test_gateway_error_propagates_after_cleanup(self):
        ctx = Fake([[1, "", True]], RuntimeError("gateway error"))
        with self.assertRaisesRegex(RuntimeError, "gateway error"):
            await handle(request(), ctx)
        self.assertIn("rmdir", ctx.commands[-1])

    async def test_invalid_input_before_exec(self):
        ctx = Fake([])
        for req in (request("/app/../test.pdf"), request("/app/.env/1.jpg"),
                    request("/app/a//b.png"), request(pages=[1, 1]),
                    request(fields=["f", "f"]), request("/tmp/scan.png", [2])):
            self.assertEqual((await handle(req, ctx)).error.code, "INVALID_INPUT")
        self.assertFalse(ctx.commands)

    async def test_invalid_outcomes(self):
        req = request()
        ctx = Fake([[9, "bad", True]])
        self.assertEqual((await handle(req, ctx)).error.code, "UNAVAILABLE")
        self.assertFalse(ctx.calls)
        ctx = Fake([[1, "good", False]], "never include raw response")
        res = check(req, await handle(req, ctx))
        self.assertEqual(res.error.code, "AMBIGUOUS")
        self.assertNotIn("never include", str(res))
        ctx = Fake([[1, "good", False]], '{"fields":{"total":{},"total":{}}}')
        self.assertEqual((await handle(req, ctx)).error.code, "AMBIGUOUS")
        prose = 'Dưới đây là kết quả:\n\n```json\n{"fields":{"total":{"value":42,"page":1,"region":"row 1","uncertain":false}}}\n```'
        ctx = Fake([[1, "total 42", False]], prose)
        ok = check(req, await handle(req, ctx))
        self.assertTrue(ok.success)
        self.assertEqual(ok.data["values"]["total"], 42)

    async def test_unreadable_digit_or_missing_region(self):
        ctx = Fake([[1, "", True]], json.dumps({"fields": {
            "total": {"value": "2[?]0", "page": 1, "region": "line 1"},
            "date": {"value": "1/2", "page": 1}}}))
        req = request("/tmp/scan.png")
        res = check(req, await handle(req, ctx))
        self.assertEqual(res.data["uncertain"], ["total", "date"])


@unittest.skipUnless(all(importlib.util.find_spec(name) for name in
                         ("reportlab", "PIL", "pypdfium2")), "optional PDF fixtures")
class ReaderTests(unittest.TestCase):
    def test_real_text_and_rotated_raster_page(self):
        from PIL import Image, ImageDraw, ImageFilter
        from reportlab.pdfgen.canvas import Canvas
        from reportlab.lib.utils import ImageReader
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp).resolve()
            pdf, dest = root / "sample.pdf", root / "cache"
            canvas = Canvas(str(pdf))
            canvas.drawString(20, 700, "Total: 170")
            canvas.showPage()
            image = Image.new("RGB", (400, 400), "white")
            ImageDraw.Draw(image).text((25, 25), "17", fill="black")
            image = image.rotate(90).filter(ImageFilter.GaussianBlur(radius=1))
            canvas.drawImage(ImageReader(image), 50, 50, 400, 400)
            canvas.showPage()
            canvas.save()
            result = subprocess.run(
                [sys.executable, "-I", "-c", READER, json.dumps([str(pdf), [1, 2], str(dest)])],
                capture_output=True, text=True, check=True, timeout=30)
            pages = json.loads(result.stdout)["pages"]
            self.assertEqual(pages[0], [1, "Total: 170", False])
            self.assertEqual(pages[1], [2, "", True])
            with Image.open(dest / "2.png") as scan:
                self.assertLessEqual(max(scan.size), 1801)
