"""Synthetic fixtures only. qa.verify re-reads observed values through ctx."""
import unittest

from team_agent import qa
from team_agent.contracts import Request, check


async def call(tool, ctx=None, **args):
    req = Request(version="2.1", call_id="t", timeout_ms=5000,
                  args={"tool": tool, **args})
    return check(req, await qa.handle(req, ctx))


def verify_args(**kw):
    base = dict(artifact="ket_qua.csv", expected={"rows": 3},
                observed={"rows": 3}, evidence=["readback"], uncertain=[])
    return base | kw


class Reback:
    """Fake ctx.infer: canned replies, one per call."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []

    async def infer(self, prompt, images, timeout_ms):
        self.prompts.append(prompt)
        return self.replies.pop(0)


class QaTests(unittest.IsolatedAsyncioTestCase):
    async def test_readback_from_ctx(self):
        ctx = Reback(['{"rows": 3}'])
        res = await call("qa.verify", ctx=ctx, **verify_args())
        self.assertEqual(res.data["verdict"], "PASS")
        self.assertIn("ket_qua.csv", ctx.prompts[0])
        self.assertIn("rows", ctx.prompts[0])

    async def test_readback_overrides_stale_observed(self):
        """A stale claimed value that the re-read contradicts must not PASS."""
        ctx = Reback(['{"rows": 5}'])
        res = await call("qa.verify", ctx=ctx, **verify_args(observed={"rows": 3}))
        self.assertEqual(res.data["verdict"], "REPAIR")
        self.assertIn("mismatch: rows", res.data["issues"])

    async def test_repair_then_pass(self):
        """First readback disagrees, second (post-repair) readback agrees."""
        ctx = Reback(['{"rows": 4}', '{"rows": 3}'])
        first = await call("qa.verify", ctx=ctx, **verify_args())
        self.assertEqual(first.data["verdict"], "REPAIR")
        second = await call("qa.verify", ctx=ctx, **verify_args())
        self.assertEqual(second.data["verdict"], "PASS")

    async def test_no_ctx_keeps_fixture_path(self):
        """ctx without infer stays the synthetic fixture path (demo, contract tests)."""
        res = await call("qa.verify", ctx=None, **verify_args())
        self.assertEqual(res.data["verdict"], "PASS")

    async def test_readback_failure_blocks(self):
        ctx = Reback(['not json'])
        res = await call("qa.verify", ctx=ctx, **verify_args())
        self.assertEqual(res.data["verdict"], "BLOCKED")
        self.assertIn("unreadable readback", res.data["issues"])

    async def test_infer_exception_blocks(self):
        class Dead:
            async def infer(self, prompt, images, timeout_ms):
                raise RuntimeError("gateway down")

        res = await call("qa.verify", ctx=Dead(), **verify_args())
        self.assertEqual(res.data["verdict"], "BLOCKED")
        self.assertTrue(any("readback failed" in i for i in res.data["issues"]))

    async def test_non_object_readback_blocks(self):
        ctx = Reback(['[1, 2]'])
        res = await call("qa.verify", ctx=ctx, **verify_args())
        self.assertEqual(res.data["verdict"], "BLOCKED")

    async def test_none_readback_blocks(self):
        """Regression: ctx.infer returning None must block, not crash (E-verify)."""
        ctx = Reback([None])
        res = await call("qa.verify", ctx=ctx, **verify_args())
        self.assertEqual(res.data["verdict"], "BLOCKED")
        self.assertIn("unreadable readback", res.data["issues"])

    async def test_empty_evidence_still_blocked(self):
        ctx = Reback(['{"rows": 3}'])
        res = await call("qa.verify", ctx=ctx, **verify_args(evidence=["   "]))
        self.assertEqual(res.data["verdict"], "BLOCKED")
        self.assertIn("no evidence", res.data["issues"])

    async def test_modes_live_through_ctx(self):
        ctx = Reback(['{"n": 3}'])
        res = await call("qa.verify", ctx=ctx,
                         **verify_args(expected={"n": "integer"}, observed={},
                                       mode="schema"))
        self.assertEqual(res.data["verdict"], "PASS")


if __name__ == "__main__":
    unittest.main()
