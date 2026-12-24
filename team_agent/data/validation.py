"""Compare a fresh readback. Preserve ordered CSV rows, including duplicates."""
from decimal import Decimal
import json


def same(left, right):
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
        right, sort_keys=True, allow_nan=False)


def subset_same(expected, actual):
    if isinstance(expected, dict) and isinstance(actual, dict):
        if not expected:
            return not actual
        return all(k in actual and subset_same(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list) and isinstance(actual, list):
        if not expected:
            return not actual
        return len(expected) <= len(actual) and all(
            subset_same(e, a) for e, a in zip(expected, actual)
        )
    return same(expected, actual)


def matches_type(value, kind):
    types = {"string": str, "integer": int, "number": (int, float),
             "boolean": bool, "object": dict, "array": list, "null": type(None)}
    allowed = types[kind]
    return type(value) in allowed if isinstance(allowed, tuple) else type(value) is allowed


def compare(a):
    issues = [f"uncertain: {k}" for k in a.uncertain]
    if not any(e.strip() for e in a.evidence):
        issues.append("no evidence")
    issues.extend(f"missing: {k}" for k in a.expected if k not in a.observed)
    if issues:
        return "BLOCKED", issues
    if a.mode != "subset":
        issues.extend(f"extra: {k}" for k in sorted(a.observed.keys() - a.expected.keys()))
    for key, expected in a.expected.items():
        actual = a.observed[key]
        if a.mode == "schema":
            ok = matches_type(actual, expected)
        elif a.mode == "numeric":
            ok = matches_type(actual, "number") and abs(
                Decimal(str(actual)) - Decimal(str(expected))) <= Decimal(str(a.tolerance))
        elif a.mode == "subset":
            ok = subset_same(expected, actual)
        else:
            ok = same(expected, actual)
        if not ok:
            issues.append(f"mismatch: {key}")
    return ("REPAIR" if issues else "PASS"), issues
