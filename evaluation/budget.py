"""Offline team ledger. Feed one row per unique gateway response across all runs."""
from collections import Counter

LIMITS = {"N1": 20_000_000, "N2": 10_000_000, "N3": 20_000_000,
          "N4": 15_000_000, "batch": 65_000_000, "reserve": 20_000_000}


def balances(rows):
    used = Counter()
    seen = {}
    for response_id, pool, tokens in rows:
        if not response_id or pool not in LIMITS or type(tokens) is not int or tokens < 0:
            raise ValueError("invalid usage record")
        if response_id in seen:
            if seen[response_id] != (pool, tokens):
                raise ValueError("conflicting usage")
            continue
        seen[response_id] = pool, tokens
        used[pool] += tokens
    return {pool: limit - used[pool] for pool, limit in LIMITS.items()}
