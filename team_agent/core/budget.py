"""Per-task conservative token reservation."""


class QuotaExceeded(RuntimeError):
    pass


class TokenBudget:
    def __init__(self, limit=400_000, context_limit=64_000):
        if type(limit) is not int or limit <= 0:
            raise ValueError("token quota must be a positive integer")
        if type(context_limit) is not int or context_limit <= 0:
            raise ValueError("context limit must be a positive integer")
        self.limit = limit
        self.context_limit = context_limit
        self.remaining = limit

    @staticmethod
    def _estimate(value):
        if isinstance(value, dict):
            if value.get("type") == "image_url":
                return 4_000
            return sum(TokenBudget._estimate(item) for item in value.values())
        if isinstance(value, (list, tuple)):
            return sum(TokenBudget._estimate(item) for item in value)
        if isinstance(value, str):
            if value.startswith("data:image/"):
                return 4_000
            return (len(value.encode("utf-8")) + 2) // 3
        return 0

    def reserve(self, messages, max_tokens, context_limit=None):
        estimated_input = max(1, self._estimate(messages))
        if type(max_tokens) is not int or max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        ctx_limit = self.context_limit if context_limit is None else context_limit
        if type(ctx_limit) is not int or ctx_limit <= 0:
            raise ValueError("context limit must be a positive integer")
        available = min(self.remaining, ctx_limit) - estimated_input
        if available <= 0:
            raise QuotaExceeded("task context or token quota exhausted")
        reserved_output = min(max_tokens, available)
        reserved = estimated_input + reserved_output
        self.remaining -= reserved
        return {
            "estimated_input": estimated_input,
            "max_tokens": reserved_output,
            "reserved": reserved,
            "_done": False,
        }

    def settle(self, reservation, actual):
        if reservation.get("_done"):
            return
        reservation["_done"] = True
        if type(actual) is int and actual >= 0:
            self.remaining = min(self.limit, self.remaining + reservation["reserved"] - actual)

    def release(self, reservation):
        if not reservation or reservation.get("_done"):
            return
        reservation["_done"] = True
        self.remaining = min(self.limit, self.remaining + reservation["reserved"])
