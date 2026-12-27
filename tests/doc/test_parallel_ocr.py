"""Tests for parallel multi-page OCR and deadlock-free shared adapter semaphore."""
import asyncio
import json
import shlex
import unittest

from team_agent.contracts import Request, check
from team_agent.doc import handle


class ParallelFakeCtx:
    def __init__(self, page_count=6, delay=0.05, has_sem=False):
        self.page_count = page_count
        self.delay = delay
        self.active = 0
        self.max_active = 0
        self.commands = []
        self.infer_calls = []
        if has_sem:
            self._sem = asyncio.Semaphore(4)

    async def exec(self, command, timeout_ms):
        self.commands.append(command)
        if command.startswith("rm "):
            return 0, "", ""
        pages = [[i, "", True] for i in range(1, self.page_count + 1)]
        return 0, json.dumps({"pages": pages}), ""

    async def infer(self, prompt, images, timeout_ms):
        self.infer_calls.append((prompt, images))
        if not images:
            return '{"fields":{"total":{"value":42,"page":6,"region":"footer"}}}'
        if hasattr(self, "_sem"):
            # Simulate HarborAdapter.complete() acquiring self._sem around HTTP call.
            async with self._sem:
                return await self._work(images)
        return await self._work(images)

    async def _work(self, images):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.delay)
            return f"Page text for {images[0]}"
        finally:
            self.active -= 1


class ParallelOcrTests(unittest.IsolatedAsyncioTestCase):
    async def test_6_scan_pages_run_in_parallel_capped_at_4(self):
        ctx = ParallelFakeCtx(page_count=6, delay=0.08, has_sem=False)
        req = Request(version="2.1", call_id="p1", timeout_ms=30000, args={
            "tool": "doc.extract", "path": "/app/files/scan6.pdf", "pages": None, "fields": ["total"],
        })
        start = asyncio.get_running_loop().time()
        res = check(req, await handle(req, ctx))
        elapsed = asyncio.get_running_loop().time() - start
        self.assertTrue(res.success)
        self.assertEqual(res.data["values"]["total"], 42)
        self.assertGreaterEqual(ctx.max_active, 2)
        self.assertLessEqual(ctx.max_active, 4)
        # Sequential 6 * 0.08s = 0.48s; parallel cap 4 finishes in ~0.16s.
        self.assertLess(elapsed, 0.35)
        # Verify page ordering preserved in final extraction prompt.
        final_prompt = ctx.infer_calls[-1][0]
        positions = [final_prompt.find(f"/{i}.png") for i in range(1, 7)]
        self.assertEqual(positions, sorted(positions))

    async def test_adapter_owned_sem_does_not_deadlock(self):
        ctx = ParallelFakeCtx(page_count=6, delay=0.05, has_sem=True)
        req = Request(version="2.1", call_id="p2", timeout_ms=30000, args={
            "tool": "doc.extract", "path": "/app/files/scan6.pdf", "pages": None, "fields": ["total"],
        })
        res = check(req, await asyncio.wait_for(handle(req, ctx), timeout=2.0))
        self.assertTrue(res.success)
        self.assertLessEqual(ctx.max_active, 4)


if __name__ == "__main__":
    unittest.main()
