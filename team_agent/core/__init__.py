"""N1: per-task routing, time budget, short memory and bounded repair."""
import asyncio
from time import monotonic
from .. import data, ui, doc, qa
from ..contracts import Request, Result, Failure, check, Observe, Act, Write, Run

from ..ui.validation import confirmed


class Core:
    def __init__(self, ctx, handlers=None, seconds=600, trajectory=None):
        self.ctx = ctx
        self.routes = {"data":data.handle, "ui":ui.handle, "doc":doc.handle, "qa":qa.handle}
        self.routes.update(handlers or {})
        self.deadline = monotonic() + min(seconds, 600)
        self.trajectory = trajectory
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
        handler = self.routes.get(a.tool.split(".")[0])
        if handler is None:
            raise ValueError("tool handler is unavailable")
        if isinstance(a, Act):
            if a.operation_id in self.operations:
                raise ValueError(f"duplicate operation_id {a.operation_id!r} — use a NEW unique operation_id (e.g. 'step-{len(self.operations)+1}')")
            self.operations.add(a.operation_id)
        self.memory.append((req, None))
        idx = len(self.memory)-1
        started = monotonic()
        cancelled = None
        try:
            async with asyncio.timeout(req.timeout_ms / 1000):
                res = await handler(req, self.ctx)
        except asyncio.CancelledError as exc:
            res = self._failure(req, a, "task cancelled")
            cancelled = exc
        except TimeoutError:
            res = self._failure(req, a, "deadline", timeout=True)
        except Exception as exc:
            if type(exc).__name__ in {"APIConnectionError", "APITimeoutError", "RateLimitError",
                                     "InternalServerError", "ServiceUnavailableError", "QuotaExceeded"}:
                raise
            res = self._failure(req, a, type(exc).__name__)
        else:
            try:
                res = check(req, res)
            except Exception as exc:
                res = self._failure(req, a, f"invalid handler result: {type(exc).__name__}: {exc}")
        self.memory[idx] = (req, res)
        if self.trajectory is not None:
            self.trajectory.append({
                "type": "tool",
                "call_id": req.call_id,
                "request": req.model_dump(mode="json"),
                "result": res.model_dump(mode="json"),
                "elapsed_ms": int((monotonic() - started) * 1000),
            })
        if isinstance(a, Act) and res.error and (
            res.error.code in ("INVALID_INPUT", "STATE_CHANGED")
            or (res.error.code == "VERIFY_FAILED" and ("screen unchanged" in res.error.message or "rejected HTTP 4" in res.error.message))
        ):
            self.operations.discard(a.operation_id)
        if res.error and res.error.code == "UNKNOWN_EFFECT":
            if self.pending is None:
                self.pending = a
                self.pending_since = len(self.memory) - 1
        elif isinstance(a, Observe) and isinstance(self.pending, Act):
            if idx > self.pending_since and confirmed(self.pending, a, res):
                self.pending = None
        if cancelled is not None:
            raise cancelled
        return res

    @staticmethod
    def _failure(req, args, message, timeout=False):
        mutation = isinstance(args, (Act, Write, Run))
        code = "UNKNOWN_EFFECT" if mutation else "TIMEOUT" if timeout else "INTERNAL"
        return Result(version=req.version, call_id=req.call_id, success=False,
                      data={}, evidence=[], error=Failure(
                          code=code, message=message[:500], retryable=timeout and not mutation))

    def reject(self, tool, args, message):
        call_id = f"c{len(self.memory)+1}"
        result = Result(version="2.1", call_id=call_id, success=False, data={}, evidence=[],
                        error=Failure(code="INVALID_INPUT", message=message[:500], retryable=False))
        self.memory.append((None, result))
        if self.trajectory is not None:
            self.trajectory.append({
                "type": "tool",
                "call_id": call_id,
                "request": {"tool": tool, "args": args},
                "result": result.model_dump(mode="json"),
            })
        return result

    async def run(self, plan, repair_limit=1):
        """plan(core, issues) performs steps and returns arguments for qa.verify."""
        issues = []
        for _ in range(repair_limit + 1):
            left = self.deadline - monotonic()
            if left <= 0:
                return "BLOCKED"
            try:
                async with asyncio.timeout(left):
                    facts = await plan(self, issues)
            except TimeoutError:
                return "BLOCKED"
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
