"""N4 owns verdicts. N2 and N3 supply independent readbacks."""
from ..contracts import Result, Verify
from ..data.validation import compare


async def handle(req, ctx):
    if not isinstance(req.args, Verify):
        raise ValueError("qa.verify required")
    verdict, issues = compare(req.args)
    return Result(version=req.version, call_id=req.call_id, success=True,
                  data=dict(verdict=verdict, issues=issues), error=None,
                  evidence=req.args.evidence or ["no observation supplied"])
