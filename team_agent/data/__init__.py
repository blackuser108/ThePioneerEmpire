from ..contracts import Context, Failure, Request, Result


async def handle(req: Request, ctx: Context) -> Result:
    """Replace this stub with the data implementation."""
    return Result(
        version="2.1", call_id=req.call_id, success=False, data={}, evidence=[],
        error=Failure(code="UNAVAILABLE", message="data handler pending", retryable=False),
    )
