from ..contracts import Context, Failure, Request, Result


async def handle(req: Request, ctx: Context) -> Result:
    """Replace this stub with the doc implementation."""
    return Result(
        version="2.1", call_id=req.call_id, success=False, data={}, evidence=[],
        error=Failure(code="UNAVAILABLE", message="doc handler pending", retryable=False),
    )
