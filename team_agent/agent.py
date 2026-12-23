"""N1 integration seam. This is not a Harbor BaseAgent yet."""
from .core import Core

async def run_task(ctx, plan, handlers=None):
    return await Core(ctx, handlers).run(plan)
