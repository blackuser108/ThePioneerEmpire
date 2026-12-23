import unittest
from evaluation.budget import balances, LIMITS
from team_agent.contracts import Result
from team_agent.core import Core
from test_contract import CASES


class Changes(unittest.IsolatedAsyncioTestCase):
    async def verify(self, expected, observed, **kw):
        result = await Core(None).call(tool="qa.verify", artifact="test",
            evidence=["readback"], uncertain=[], expected=expected, observed=observed, **kw)
        return result.data["verdict"]

    async def test_extra(self):
        self.assertEqual(await self.verify({"n":3}, {"n":3,"x":1}), "REPAIR")

    async def test_duplicate_row(self):
        self.assertEqual(await self.verify({"rows":[1]}, {"rows":[1,1]}), "REPAIR")

    async def test_subset(self):
        self.assertEqual(await self.verify({"n":3}, {"n":3,"x":1}, mode="subset"), "PASS")

    async def test_schema(self):
        for value, verdict in [(3,"PASS"), (True,"REPAIR")]:
            self.assertEqual(await self.verify({"n":"integer"}, {"n":value}, mode="schema"), verdict)

    async def test_numeric(self):
        for value, verdict in [(1.1,"PASS"), (1.11,"REPAIR"), (True,"REPAIR")]:
            self.assertEqual(await self.verify({"n":1}, {"n":value}, mode="numeric", tolerance=0.1), verdict)
        with self.assertRaises(ValueError):
            await self.verify({"n":1}, {"n":1}, mode="numeric")

    async def test_recovery(self):
        async def ui(req, ctx):
            if req.args.tool == "ui.act":
                raise TimeoutError
            return Result(version=req.version, call_id=req.call_id, success=True,
                          evidence=["fresh"], data={"state":ctx["state"],"elements":[]}, error=None)

        core = Core({"state":"draft"}, {"ui":ui})
        act = CASES["ui.act"][0]
        await core.call(tool="ui.act", **act)
        await core.call(tool="ui.observe", target=act["target"])
        self.assertTrue(core.blocked)
        core.ctx["state"] = "saved"
        await core.call(tool="ui.observe", target="another")
        self.assertTrue(core.blocked)
        await core.call(tool="ui.observe", target=act["target"])
        self.assertFalse(core.blocked)
        with self.assertRaises(ValueError):
            await core.call(tool="ui.act", **act)
        result = await core.call(tool="data.write", **CASES["data.write"][0])
        self.assertEqual(result.error.code, "UNAVAILABLE")  # reached the data stub

    def test_budget(self):
        self.assertEqual(sum(LIMITS.values()), 150_000_000)
        row = ("id", "N2", 100)
        self.assertEqual(balances([row,row])["N2"], 9_999_900)
        with self.assertRaises(ValueError):
            balances([row, ("id","batch",100)])
