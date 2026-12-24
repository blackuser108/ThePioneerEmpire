"""Synthetic, opt-in VNPT T/V/F1/F2 checks. No reads of competition files."""
import asyncio
import base64
import json
from pathlib import Path
import time

from team_agent.core.harbor_adapter import MODELS, GATEWAY, gateway_client, HarborAdapter
from team_agent.core.budget import TokenBudget
from team_agent.core.trajectory import Trajectory

ADD = {"type": "function", "function": {"name": "add_numbers",
       "description": "Add two integers", "parameters": {
           "type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
           "required": ["a", "b"], "additionalProperties": False}}}
SYSTEM = {"role": "system", "content": "Follow the requested output format exactly. No markdown."}


async def probe(key, image, code, logdir):
    budget = TokenBudget(limit=180000)
    seen = set()
    for model in MODELS:
        trace = Trajectory(Path(logdir) / model.split("/")[-1])
        async with gateway_client(GATEWAY, key, model) as client:
            adapter = HarborAdapter(None, client, model, time.monotonic()+180, budget, trace)
            for phase, content in [
                ("T", 'Return only JSON {"sum": integer} for 17 plus 25.'),
                ("V", [{"type": "text", "text": "Read the digits in the image. Return only the digits."},
                       {"type": "image_url", "image_url": {"url": "data:image/png;base64," +
                                                        base64.b64encode(image).decode()}}]),
                ("F1", "Call add_numbers with a=19 and b=28. After the tool replies return only the integer."),
                ("F2", None)
            ]:
                if content is not None:
                    messages = [SYSTEM, {"role": "user", "content": content}]
                try:
                    choice = {"type": "function", "function": {"name": ADD["function"]["name"]}}
                    response = await adapter.complete(
                        messages, 1024, [ADD] if phase.startswith("F") else None,
                        tool_choice=choice if phase == "F1" else None,
                    )
                    msg = response.choices[0].message
                    usage = response.usage.total_tokens if response.usage else None
                    event = json.loads(trace.path.read_text("utf8"))["events"][-1]
                    valid = (response.id not in seen and event["response_id"] == response.id
                             and event["response"]["id"] == response.id and event["model"] == model
                             and bool(msg.content or msg.tool_calls))
                    seen.add(response.id)
                    raw = (msg.content or "").strip()
                    if phase == "T":
                        try:
                            result = json.loads(raw)
                            ok = result == {"sum": 42} and type(result["sum"]) is int
                        except ValueError:
                            ok = False
                    elif phase == "V":
                        ok = raw == code
                    elif phase == "F1":
                        calls = msg.tool_calls or []
                        ok = len(calls) == 1 and bool(calls[0].id) and calls[0].function.name == "add_numbers"
                        if ok:
                            try:
                                args = json.loads(calls[0].function.arguments)
                                ok = args == {"a": 19, "b": 28} and all(type(i) is int for i in args.values())
                            except ValueError:
                                ok = False
                        if ok:
                            messages = messages + [
                                {"role": "assistant", "content": msg.content,
                                 "tool_calls": [calls[0].model_dump(exclude_none=True)]},
                                {"role": "tool", "tool_call_id": calls[0].id, "content": str(sum(args.values()))}]
                    else:
                        ok = raw == "47" and not msg.tool_calls
                    print(model, phase, bool(ok), "trace", valid, "usage", usage, flush=True)
                    if not usage:
                        return
                    if phase == "F1" and not ok:
                        break
                except Exception as exc:
                    print(model, phase, type(exc).__name__, getattr(exc, "status_code", None), flush=True)
                    return
    print("budget charged", budget.limit - budget.remaining)
