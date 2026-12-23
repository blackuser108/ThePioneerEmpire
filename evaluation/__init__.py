"""N4 offline evaluation; only compare repeated trials of ONE task/revision."""
def stable_three(scores, pass_score=1.0):
    if len(scores) != 3 or any(s is None for s in scores):
        return None
    return all(s >= pass_score for s in scores)
