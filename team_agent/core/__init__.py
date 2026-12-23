"""N1: per-task routing, time budget, short memory and bounded repair."""
import asyncio
from time import monotonic
from .. import data, ui, doc, qa
from ..contracts import Request, Result, Failure, check, Observe, Act, Write, Run

from ..ui.validation import confirmed


class Core:
    def __init__(self, ctx, handlers=None, seconds=600):
        self.ctx = ctx
        self.routes = {"data":data.handle, "ui":ui.handle, "doc":doc.handle, "qa":qa.handle}
        self.routes.update(handlers or {})
        self.deadline = monotonic() + min(seconds, 600)
        self.memory = []
        self.operations = set()
        self.pending = None
        self.pending_since = -1

    @property
    def blocked(self):
        return self.pending is not None

    async def call(self, timeout_ms=30000, **args):
        left = int((self.deadline - monotonic()) * 1000)
        if left <= 0:
            raise TimeoutError("task budget exhausted")
        req = Request(version="2.1", call_id=f"c{len(self.memory)+1}",
                      timeout_ms=min(timeout_ms, left), args=args)
        a = req.args
        if self.blocked and isinstance(a, (Act, Write, Run)):
            raise ValueError("unknown effect: no further mutations")
        handler = self.routes[a.tool.split(".")[0]]
        if isinstance(a, Act):
            if a.operation_id in self.operations:
                raise ValueError("duplicate operation")
            self.operations.add(a.operation_id)
        self.memory.append((req, None))
        idx = len(self.memory)-1
        try:
            async with asyncio.timeout(req.timeout_ms / 1000):
                res = await handler(req, self.ctx)
        except TimeoutError:
            mutation = isinstance(a, (Act, Write, Run))
            res = Result(version="2.1", call_id=req.call_id, success=False,
                data={}, evidence=[], error=Failure(code="UNKNOWN_EFFECT" if mutation else "TIMEOUT",
                    message="deadline", retryable=not mutation))
        res = check(req, res)
        self.memory[idx] = (req, res)
        if res.error and res.error.code == "UNKNOWN_EFFECT":
            if self.pending is None:
                self.pending = a
                self.pending_since = len(self.memory) - 1
        elif isinstance(a, Observe) and isinstance(self.pending, Act):
            if idx > self.pending_since and confirmed(self.pending, a, res):
                self.pending = None
        return res

    async def run(self, plan, repair_limit=1):
        """plan(core, issues) performs steps and returns arguments for qa.verify."""
        issues = []
        for _ in range(repair_limit + 1):
            facts = await plan(self, issues)
            if isinstance(self.pending, Act):
                await self.call(tool="ui.observe", target=self.pending.target)
            if self.blocked:
                return "BLOCKED"
            review = await self.call(tool="qa.verify", **facts)
            if not review.success:
                return "BLOCKED"
            verdict = review.data["verdict"]
            if verdict != "REPAIR":
                return verdict
            issues = review.data["issues"]
        return "BLOCKED"
