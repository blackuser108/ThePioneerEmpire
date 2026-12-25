"""Bounded file and tabular operations for the v2.1 data tools."""
import base64
import json
import shlex
import zlib

from ..contracts import Context, Failure, Request, Result
from .worker import WORKER


_PACKED = base64.b85encode(zlib.compress(WORKER.encode("utf-8"), 9)).decode("ascii")
_BOOTSTRAP = f"import base64,zlib; exec(zlib.decompress(base64.b85decode({_PACKED!r})))"


def _worker_command(req):
    payload = json.dumps({
        "version": req.version,
        "call_id": req.call_id,
        "args": req.args.model_dump(mode="json"),
    }, ensure_ascii=False, allow_nan=False)
    return "python3 -I -c {} {}".format(shlex.quote(_BOOTSTRAP), shlex.quote(payload))


def _transport_failure(req, code, message):
    return Result(
        version=req.version,
        call_id=req.call_id,
        success=False,
        data={},
        evidence=[],
        error=Failure(code=code, message=message, retryable=False),
    )


def _reject_json_constant(value):
    raise ValueError(f"invalid JSON number: {value}")


async def handle(req: Request, ctx: Context) -> Result:
    execute = getattr(ctx, "exec", None)
    if execute is None:
        return _transport_failure(req, "UNAVAILABLE", "task container execution is unavailable")

    write = req.args.tool == "data.write"
    try:
        command = _worker_command(req)
        if len(command.encode("utf-8")) > 120_000:
            return _transport_failure(req, "INVALID_INPUT", "request too large for task execution")
        exit_code, stdout, stderr = await execute(command, req.timeout_ms)
        if type(exit_code) is not int or not isinstance(stdout, str) or not isinstance(stderr, str):
            raise ValueError("task container returned an invalid execution result")
        if exit_code != 0:
            if write:
                return _transport_failure(req, "UNKNOWN_EFFECT",
                                          "task container failed after dispatch; read output before retrying")
            return _transport_failure(req, "INTERNAL", "task container data operation failed")
        try:
            response = json.loads(stdout, parse_constant=_reject_json_constant)
        except ValueError:
            tail = stdout.strip().splitlines()[-1] if stdout.strip() else ""
            if not tail.startswith("{"):
                raise
            response = json.loads(tail, parse_constant=_reject_json_constant)
        result = Result.model_validate(response)
        if result.call_id != req.call_id or result.version != req.version:
            raise ValueError("task container returned a mismatched response")
        return result
    except TimeoutError:
        if write:
            return _transport_failure(req, "UNKNOWN_EFFECT",
                                      "task container timed out after dispatch; read output before retrying")
        return _transport_failure(req, "TIMEOUT", "task container data operation timed out")
    except (OSError, RuntimeError):
        if write:
            return _transport_failure(req, "UNKNOWN_EFFECT",
                                      "task container failed after dispatch; read output before retrying")
        return _transport_failure(req, "UNAVAILABLE", "task container execution failed")
    except (ValueError, TypeError):
        if write:
            return _transport_failure(req, "UNKNOWN_EFFECT",
                                      "write result is unknown; read output before retrying")
        return _transport_failure(req, "INTERNAL", "invalid task container response")
