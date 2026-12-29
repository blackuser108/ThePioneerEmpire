"""N4 owns verdicts. N2 and N3 supply independent readbacks.

Both sides need their own trustworthy source. Observed is re-read from the
artifact through ctx.exec (readback.re_read). Expected must cite a source the
task granted: an `instruction:` excerpt, or a /app|/tmp source path distinct
from the output artifact. Paths are existence-checked through ctx.exec, which establishes
provenance but does not prove the correctness of a transformation. A missing or unverifiable
source is reported through a.uncertain, which the contract's compare() turns
into BLOCKED, so the verdict never contradicts the pinned comparison. Only an
explicit ctx=None (identified synthetic fixture: demo, contract tests) keeps
claimed values on both sides."""
import re

from .readback import re_read

from ..contracts import Result, Verify
from ..data.validation import compare

PATH = re.compile(r"^(/app|/tmp)/[A-Za-z0-9._][A-Za-z0-9._/-]*$")


def _source_kind(entry, artifact):
    text = entry.strip()
    if text.startswith("instruction:") and len(text) > len("instruction:"):
        return "instruction"
    base = text.partition("#")[0] if text.startswith(("/app/", "/tmp/")) else text
    if PATH.match(base) and ".." not in base and base != artifact:
        return "path"
    return None


def _valid_known_sources(ctx):
    return sorted(
        s for s in getattr(ctx, "sources", ())
        if isinstance(s, str) and s.startswith(("/app/", "/tmp/web_att_")) and not s.startswith("/app/output/") and "/." not in s
    )[:4]


def sample_instruction_evidence(ctx):
    instr = getattr(ctx, "instruction", "") or ""
    for line in instr.splitlines():
        clean = " ".join(re.sub(r"[*`]+", "", line).split()).strip()
        if len(clean) >= 20:
            return "instruction:" + clean[:80]
    clean = " ".join(re.sub(r"[*`]+", "", instr).split()).strip()
    return ("instruction:" + clean[:80]) if len(clean) >= 15 else ""


def _instruction_matches(excerpt, instr):
    if not excerpt:
        return False
    if excerpt in instr:
        return True
    norm_in = " ".join(re.sub(r"[*`]+", "", instr).split())
    norm_ex = " ".join(re.sub(r"[*`]+", "", excerpt).split())
    if norm_ex and (norm_ex in norm_in or (len(norm_ex) >= 15 and norm_ex.casefold() in norm_in.casefold())):
        return True
    norm_in_cf = norm_in.casefold()
    for clause in re.split(r"[;\n]+", norm_ex):
        part = clause.strip()
        if len(part) >= 20 and (part in norm_in or part.casefold() in norm_in_cf):
            return True
    return False


async def _blocked_uncertain(a, ctx):
    """Uncertain entries that must keep this verify from passing. Empty means go."""
    kinds = [_source_kind(e, a.artifact) for e in a.evidence]
    known = _valid_known_sources(ctx)
    sample = sample_instruction_evidence(ctx)
    if not any(kinds):
        if known:
            hint = f" (use evidence={known!r})"
        elif sample:
            hint = f" (use evidence=[{sample!r}])"
        else:
            hint = " (use evidence=['instruction:<exact literal substring from prompt>'])"
        return ["expected has no independent source" + hint]
    out = []
    instr_ok = False
    instr_bad = 0
    for entry, kind in zip(a.evidence, kinds):
        if kind == "instruction":
            excerpt = entry.strip().partition(":")[2].strip()
            instr = getattr(ctx, "instruction", excerpt)
            if _instruction_matches(excerpt, instr):
                instr_ok = True
            else:
                instr_bad += 1
            continue
        if kind != "path":
            continue
        text = entry.strip().partition("#")[0]
        known_sources = getattr(ctx, "sources", None)
        if (text.endswith("/") and text.startswith(("/app/", "/tmp/web_att_"))
                and not text.startswith("/app/output/") and "/." not in text and "//" not in text
                and known_sources is not None and any(s.startswith(text) for s in known_sources)):
            continue
        if (not text.startswith(("/app/", "/tmp/web_att_")) or text.startswith("/app/output/") or "/." in text
                or "//" in text or "api-keys.json" in text
                or (known_sources is not None and text not in known_sources)):
            hint = f" (invalid={text!r}; use read input files like {known!r})" if known else (f" (invalid={text!r}; use evidence=[{sample!r}])" if sample else f" (invalid={text!r})")
            out.append("not an independent input" + hint)
            continue
        try:
            code, _, _ = await ctx.exec(f"test -f '{text}'", 5000)
        except Exception:  # noqa: BLE001 - an unverifiable source cannot PASS
            out.append(f"expected source check failed: {text}")
            continue
        if code != 0:
            out.append(f"expected source missing: {text}")
    if instr_bad and not instr_ok:
        alt = f" (use evidence={known!r})" if known else (f" (use evidence=[{sample!r}])" if sample else "")
        out.extend(["unverified instruction excerpt" + alt] * instr_bad)
    return out


async def handle(req, ctx):
    if not isinstance(req.args, Verify):
        raise ValueError("qa.verify required")
    a = req.args
    if ctx is None:
        verdict, issues = compare(a)
        return _result(req, a, verdict, issues)
    blocked = await _blocked_uncertain(a, ctx)
    note = await re_read(a, ctx, req.timeout_ms)
    if note:
        blocked.append(note)
    if blocked:
        a.uncertain = [*a.uncertain, *blocked]
    try:
        verdict, issues = compare(a)
    except ValueError:
        verdict, issues = "BLOCKED", ["unreadable readback"]
    if verdict != "PASS" and a.artifact.startswith("ui:") and isinstance(a.observed, dict) and isinstance(a.observed.get("state"), str):
        issues = [*issues, f"hint: for ui: targets pass mode='subset', expected={{'state': {a.observed['state']!r}}}, observed={{}}"]
    if (verdict == "BLOCKED" and a.artifact.lower().endswith(".xlsx")
            and any(str(i).startswith("missing:") for i in issues)
            and isinstance(a.observed, dict) and isinstance(a.observed.get("sheets"), dict)):
        issues = [*issues, f"hint: for .xlsx pass expected={{'sheets': {{'<Sheet>': [[...from row 1 col A...]]}}}} with mode='subset'; observed sheets={sorted(a.observed['sheets'])}"]
    if (verdict == "REPAIR" and a.artifact.lower().endswith(".xlsx") and "mismatch: sheets" in issues
            and isinstance(a.expected, dict) and isinstance(a.observed, dict)
            and isinstance(a.expected.get("sheets"), dict) and isinstance(a.observed.get("sheets"), dict)):
        exp_s, obs_s = a.expected["sheets"], a.observed["sheets"]
        if set(exp_s) != set(obs_s) and a.mode != "subset":
            issues = [*issues, f"hint: workbook has sheets {sorted(obs_s)}; pass mode='subset' to verify only modified sheets, or include all sheets"]
        else:
            for sn, erows in exp_s.items():
                orows = obs_s.get(sn)
                if erows != orows:
                    if not isinstance(erows, list) or not isinstance(orows, list):
                        issues = [*issues, f"hint: sheet {sn!r} must be a list of rows, or pass expected={{'cells':[{{'sheet':{sn!r},'address':'A1','value':...}}]}} for sparse cell edits"]
                    else:
                        diff_idx = next((idx for idx, (er, orow) in enumerate(zip(erows, orows)) if er != orow), None)
                        if diff_idx is not None:
                            issues = [*issues, f"hint: sheet {sn!r} row {diff_idx} expected={erows[diff_idx]!r} vs observed={orows[diff_idx]!r}"]
                        else:
                            sub_tip = "; pass mode='subset' to verify only these top rows" if (a.mode != "subset" and len(erows) < len(orows)) else ""
                            issues = [*issues, f"hint: sheet {sn!r} row count expected={len(erows)} vs observed={len(orows)}{sub_tip}"]
                    break
    if (verdict != "PASS" and a.artifact.lower().endswith(".json")
            and any(str(i).startswith("missing:") for i in issues)
            and isinstance(a.observed, dict) and a.observed):
        issues = [
            *issues,
            f"hint: {a.artifact} has top-level keys {sorted(a.observed.keys())}; pass actual JSON keys/values (never *_count summaries), or use mode='subset' with a real key/value",
        ]
    return _result(req, a, verdict, issues)


def _result(req, a, verdict, issues):
    return Result(version=req.version, call_id=req.call_id, success=True,
                  data=dict(verdict=verdict, issues=issues), error=None,
                  evidence=a.evidence or ["no observation supplied"])
