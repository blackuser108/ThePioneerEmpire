import unittest, asyncio
from demo import demo
from team_agent.core import Core
from team_agent.core.submission import missing_for_review
from evaluation import stable_three
from test_contract import CASES

class Flow(unittest.IsolatedAsyncioTestCase):
    async def test_paths(self):
        for mode, expected in [('pass',['PASS']), ('repair',['REPAIR','PASS']), ('blocked',['BLOCKED'])]:
            result, history = await demo(mode)
            self.assertEqual(result, expected[-1])
            self.assertEqual([r.data['verdict'] for q,r in history if q.args.tool=='qa.verify'], expected)
            self.assertEqual(len(set(q.call_id for q,r in history)), len(history))

    async def test_stubs(self):
        for tool in CASES:
            if tool!='qa.verify':
                self.assertEqual((await Core(None).call(tool=tool, **CASES[tool][0])).error.code,'UNAVAILABLE')

    async def test_timeout(self):
        async def slow(req, ctx):
            await asyncio.sleep(1)
        c=Core(None,{'ui':slow})
        args=CASES['ui.act'][0]
        res=await c.call(1,tool='ui.act',**args)
        self.assertEqual(res.error.code,'UNKNOWN_EFFECT')
        with self.assertRaises(ValueError):
            await c.call(tool='ui.act',**args)

    async def test_no_infinite_repair(self):
        async def plan(core, issues):
            return dict(artifact='x',expected={'n':1},observed={'n':True},evidence=['read'],uncertain=[])
        c=Core(None)
        self.assertEqual(await c.run(plan),'BLOCKED')
        self.assertEqual(len(c.memory),2)

    def test_batch(self):
        records=[(str(i),True) for i in range(100)]
        ids=[k for k,v in records]
        self.assertEqual(missing_for_review(ids,records),[])
        self.assertEqual(missing_for_review(ids,records[1:]+[('2',False)]),['0','2'])

    def test_stability(self):
        self.assertIsNone(stable_three([1,None,1]))
        self.assertFalse(stable_three([1,0,1]))
        self.assertTrue(stable_three([1,1,1]))
