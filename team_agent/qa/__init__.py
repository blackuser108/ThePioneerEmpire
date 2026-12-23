"""N4 owns verdicts. N2 and N3 supply independent readbacks."""
import json

from ..contracts import Result, Verify
from ..data.validation import compare


async def handle(req, ctx):
    if not isinstance(req.args, Verify):
        raise ValueError("qa.verify required")
    note = await re_read(req.args, ctx, req.timeout_ms)
    try:
        verdict, issues = compare(req.args)
    except ValueError:
        verdict, issues = "BLOCKED", ["unreadable readback"]
    if note:
        issues = [note, *issues]
    return Result(version=req.version, call_id=req.call_id, success=True,
                  data=dict(verdict=verdict, issues=issues), error=None,
                  evidence=req.args.evidence or ["no observation supplied"])


async def re_read(a, ctx, timeout_ms):
    """Replace claimed observed with an independent readback through ctx.infer.
    Claimed values are never proof. ctx without infer stays the synthetic
    fixture path: compare runs on the claimed values unchanged (demo/tests)."""
    if not callable(getattr(ctx, "infer", None)):
        return None
    prompt = (f"Re-read the current content of {a.artifact!r} now and reply with "
              f"one JSON object mapping exactly these fields to their observed "
              f"values, with no extra text: {sorted(a.expected)}.")
    try:
        reply = await ctx.infer(prompt, [], timeout_ms)
    except Exception as error:  # noqa: BLE001 - any failed readback must not PASS
        a.observed = {}
        return f"readback failed: {error}"
    try:
        values = json.loads(reply)
        json.dumps(values, allow_nan=False)
    except (ValueError, TypeError):
        a.observed = {}
        return "unreadable readback"
    if not isinstance(values, dict):
        a.observed = {}
        return "unreadable readback"
    a.observed = values
    return None
