"""Offline roll-up of run records for the plan's reporting duties (section 4.3).

One record per trial: token usage, duration, verdict and score, with None kept
as missing (never folded into totals or PASS counts).
"""
from __future__ import annotations


def rollup(records, pass_score=1.0):
    """records: dicts with keys tokens, seconds, verdict, score. None stays None."""
    n = len(records)
    if not n:
        return dict(trials=0, scored=0, complete=None, tokens=None,
                    seconds_median=None, seconds_p95=None, zero_score=0)
    scores = [r["score"] for r in records]
    scored = [s for s in scores if s is not None]
    seconds = sorted(r["seconds"] for r in records if r["seconds"] is not None)
    tokens = [r["tokens"] for r in records if r["tokens"] is not None]
    verdicts = [r.get("verdict") for r in records]
    complete = (len(scored) == n and all(s >= pass_score for s in scores)
                and all(v == "PASS" for v in verdicts)) if len(scored) == n else None
    return dict(
        trials=n,
        scored=len(scored),
        complete=complete,
        tokens=sum(tokens) if tokens else None,
        seconds_median=seconds[len(seconds) // 2] if seconds else None,
        seconds_p95=seconds[max(0, -1 + max(1, int(0.95 * len(seconds) + 0.5)))] if seconds else None,
        zero_score=sum(1 for s in scored if s == 0),
    )
