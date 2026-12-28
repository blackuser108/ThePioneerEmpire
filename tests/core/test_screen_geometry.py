import unittest
import base64
import json
from unittest.mock import AsyncMock, Mock


class ScreenGeometryTests(unittest.TestCase):
    def setUp(self):
        from team_agent.core.screen import GEOMETRY_SCRIPT
        ns = {}
        exec(GEOMETRY_SCRIPT, ns)
        self.measure = ns["screen_geometry"]
        self.w, self.h = 640, 400
        self.rgb = bytearray(b"\xff" * (3 * self.w * self.h))

    def line(self, x, y, width, color):
        i = 3 * (self.w * y + x)
        self.rgb[i:i + width * 3] = bytes(color) * width

    def read(self):
        return self.measure(bytes(self.rgb), self.w, self.h)

    def test_underlines_sorted_without_solid_banner(self):
        self.line(46, 134, 40, (0, 0, 238))
        self.line(71, 194, 60, (85, 26, 139))
        for y in range(220, 255):
            self.line(21, y, 125, (0, 0, 238))
        self.assertEqual(self.read()["links"], [(66, 128), (101, 188)])

    def test_moved_input_box_and_table_rows(self):
        for y in [60, 87, 114, 141]:
            self.line(40, y, 125, (80, 80, 80))
        for y in [176, 200]:
            self.line(50, y, 170, (112, 112, 112))
        self.assertEqual(self.read()["boxes"], [(135, 188, 170, 24)])

    def test_bordered_document_panel(self):
        for y in [110, 111, 280, 281]:
            self.line(43, y, 474, (98, 43, 47))
        self.assertEqual(self.read()["panel"], (43, 110, 474, 172))

    def test_no_invented_targets_or_partial_buffers(self):
        self.assertEqual(self.read(), {"links": [], "boxes": [], "panel": None})
        self.assertEqual(self.measure(b"", 60, 55), {})
        self.assertEqual(self.measure(b"", -2, 0), {})

    def test_candidate_count_is_bounded(self):
        for y in range(25, 380, 5):
            self.line(60, y, 64, (0, 0, 238))
        self.assertLessEqual(len(self.read()["links"]), 24)

    def test_detects_compact_filled_colored_button_without_wide_banner(self):
        # Compact blue button at x=260..340, y=230..258 (80x28)
        for y in range(230, 258):
            self.line(260, y, 80, (30, 100, 210))
        # Wide top header banner x=0..600, y=0..40 must NOT be classified as a button
        for y in range(0, 40):
            self.line(0, y, 600, (30, 100, 210))
        out = self.read()
        self.assertIn((300, 244, 80, 28), out["boxes"])
        self.assertFalse(any(b[2] > 260 for b in out["boxes"]))


class ScreenReaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_current_valid_geometry_reaches_prompt(self):
        from team_agent.core.harbor_adapter import HarborAdapter
        png = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()
        meta = {"mime": "image/png", "data": png, "w": 500, "h": 350}
        panel = dict(meta, geometry={"links": [[12, 20], [500, 5], ["untrusted", 5]],
                                     "boxes": [[100, 75, 180, 20], [200, 120, 180, 40], [320, 75, 36, 20]]}, detail=png)
        reader = Mock()
        reader.exec = AsyncMock(side_effect=[(0, json.dumps(d), "") for d in (panel, meta)])
        await HarborAdapter._image_url(reader, "/tmp/screen.png", 4000, grid=True)
        self.assertIn("(12, 20)", reader._screen_hint)
        self.assertIn("input centers (x,y) (100, 75)", reader._screen_hint)
        self.assertIn("textarea centers (x,y) (200, 120)", reader._screen_hint)
        self.assertIn("button centers", reader._screen_hint)
        self.assertIn("(320, 75)", reader._screen_hint)
        self.assertNotIn("180", reader._screen_hint)
        self.assertNotIn("500", reader._screen_hint)
        self.assertNotIn("untrusted", reader._screen_hint)
        self.assertEqual(reader._screen_detail, "data:image/png;base64," + png)
        await HarborAdapter._image_url(reader, "/tmp/next.png", 4000, grid=True)
        self.assertEqual(reader._screen_hint, "")
        self.assertIsNone(reader._screen_detail)
