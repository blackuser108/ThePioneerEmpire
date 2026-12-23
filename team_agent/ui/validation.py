"""Require a fresh observation of the same record and its intended state."""
def confirmed(action, observation, result):
    return (result.success and any(e.strip() for e in result.evidence)
            and observation.target == action.target
            and action.expected_before != action.expected_after
            and result.data["state"] == action.expected_after)
