"""Synthetic development example, never import from the competition agent."""
import asyncio
from team_agent.contracts import Result
from team_agent.core import Core

def ok(req, **data):
    return Result(version="2.1", call_id=req.call_id, success=True,
                  data=data, error=None, evidence=["synthetic readback"])

async def demo(mode="repair"):
    async def vision(req, ctx):
        return ok(req, values={"qty":[1,2]}, uncertain=[])
    async def computer(req, ctx):
        return ok(req, path="/tmp/demo.png", width=800, height=600)
    async def process(req, ctx):
        items = req.args.params["items"]
        return ok(req, result={"qty":sum(items)})
    async def plan(core, issues):
        shot = await core.call(tool="ui.screenshot", target="current")
        doc = await core.call(tool="doc.extract", path=shot.data["path"], fields=["qty"])
        result = await core.call(tool="data.run", engine="python", task="sum", inputs=[],
                                 params={"items":doc.data["values"]["qty"]})
        # Simulated independent observation: first display stale, or evidence missing.
        shown = 2 if mode=="repair" and not issues else 3
        return dict(artifact="preview", expected=result.data["result"], observed={"qty":shown},
                    evidence=[] if mode=="blocked" else ["simulated display"], uncertain=[])
    core = Core(None, {"ui":computer,"doc":vision,"data":process})
    return await core.run(plan), core.memory

async def main():
    for mode in ("pass","repair","blocked"):
        verdict, memory = await demo(mode)
        print(mode, "->", verdict, [r.data.get("verdict", q.args.tool) for q,r in memory])

if __name__=="__main__":
    asyncio.run(main())
