"""Harbor entrypoint plus the retained offline run_task seam."""
import asyncio
from contextlib import AsyncExitStack
import csv
import io
import json
import os
import time

try:
    from harbor.agents.base import BaseAgent, AgentCapabilities
except ModuleNotFoundError as exc:
    if exc.name != "harbor":
        raise
    BaseAgent = object
else:
    if os.name == "nt":
        # Windows offline contract tests do not require the Linux LiteLLM runtime.
        from harbor.agents.agent_auth_resolution import ModelConnectionSpec, ProviderAccess
        from harbor.models.model_api_format import ModelApiFormat
        _SPEC = ModelConnectionSpec(
            base_url_destination_names={"default": None},
            agent_provider_access=ProviderAccess(api_key_candidate_names=["OPENAI_API_KEY"],
                base_url_candidate_names=["OPENAI_BASE_URL"]),
            supported_api_formats=[ModelApiFormat.OPENAI_CHAT_COMPLETIONS])
    else:
        from harbor.agents.terminus_2.terminus_2 import Terminus2
        _SPEC = Terminus2.MODEL_CONNECTION

from .core.domain_hints import for_instruction as _domain_hints
from .core.hybrid import TaskProfile, RunState
from .core.prompts import build_system_prompt
from .core import Core
from .core.budget import QuotaExceeded, TokenBudget
from .core.harbor_adapter import HarborAdapter, _model_dump, _value
from .core.trajectory import Trajectory


DEFAULT_TOKEN_LIMIT = 1_500_000
DEFAULT_DEADLINE_SEC = 565

_GATEWAY_ERROR_NAMES = frozenset({
    "APIError", "APIConnectionError", "APITimeoutError",
    "InternalServerError", "ServiceUnavailableError",
    "RateLimitError", "BadRequestError", "APIStatusError",
})


def _is_bad_request(exc):
    return type(exc).__name__ == "BadRequestError" or getattr(exc, "status_code", None) == 400


def _is_gateway_error(exc):
    return type(exc).__name__ in _GATEWAY_ERROR_NAMES or any(
        cls.__name__ in _GATEWAY_ERROR_NAMES for cls in type(exc).__mro__
    )

_TOOLS = [
    ("data_inspect", "data.inspect", {
        "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}),
    ("data_run", "data.run", {
        "type": "object", "properties": {
            "engine": {"type": "string", "enum": ["python", "excel", "sql", "linux"]},
            "task": {"type": "string"}, "inputs": {"type": "array", "items": {"type": "string"}},
            "params": {"type": "object"},
        }, "required": ["engine", "task", "inputs", "params"]}),
    ("data_write", "data.write", {
        "type": "object", "properties": {
            "path": {"type": "string"}, "content": {}, "source": {"type": ["string", "null"]},
        }, "required": ["path", "content"]}),
    ("ui_observe", "ui.observe", {
        "type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]}),
    ("ui_screenshot", "ui.screenshot", {
        "type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]}),
    ("ui_act", "ui.act", {
        "type": "object", "properties": {
            "target": {"type": "string"},
            "action": {"type": "string", "enum": [
                "click", "type", "key", "scroll", "drag", "double_click", "wait"]},
            "value": {"type": "string"},
            "expected_before": {"type": "string"}, "expected_after": {"type": "string"},
            "operation_id": {"type": "string"},
        }, "required": ["target", "action", "value", "expected_before", "expected_after", "operation_id"]}),
    ("doc_extract", "doc.extract", {
        "type": "object", "properties": {
            "path": {"type": "string"},
            "extra_paths": {"type": ["array", "null"], "items": {"type": "string"}},
            "fields": {"type": "array", "items": {"type": "string"}},
            "pages": {"type": ["array", "null"], "items": {"type": "integer"}},
        }, "required": ["path", "fields"]}),
    ("qa_verify", "qa.verify", {
        "type": "object", "properties": {
            "artifact": {"type": "string"}, "expected": {"type": "object"},
            "observed": {"type": "object"}, "evidence": {"type": "array", "items": {"type": "string"}},
            "uncertain": {"type": "array", "items": {"type": "string"}},
            "mode": {"type": "string", "enum": ["exact", "subset", "numeric"]},
            "tolerance": {"type": ["number", "null"]},
        }, "required": ["artifact", "expected", "observed", "evidence", "uncertain"]}),
]

_TOOL_MAP = {name: tool for name, tool, schema in _TOOLS}
_OPENAI_TOOLS = [
    {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": schema,
    }}
    for (name, tool, schema), description in zip(_TOOLS, (
        "Inspect a task file.", "Run bounded data processing.", "Write and read back an output file.",
        "Observe current permitted UI state.", "Capture a screenshot of the current permitted UI.",
        'Act once on a verified UI element. On gui.local/xvfb, combine click+type(+Enter/submit) in 1 call with action="type" and JSON {"fields":[{"x":int,"y":int,"text":"..."}],"enter":true,"submit":{"x":int,"y":int}}, or chain 2 known clicks (e.g. dropdown+option) with action="click" and JSON {"clicks":[[x1,y1],[x2,y2]]}.', 'Extract text/fields from PDF/PNG/JPG. When multiple files need reading, ALWAYS batch up to 32 paths in ONE call using extra_paths with fields:["text"].',
        "Compare independently observed results to expected results (use mode=exact or subset, or numeric with tolerance).",
    ))
]


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _tool_arguments(tool, raw):
    args = json.loads(raw, object_pairs_hook=_unique_object)
    if not isinstance(args, dict):
        raise ValueError("tool arguments must be an object")
    if tool == "data.run":
        params = args.get("params")
        if isinstance(params, str) and params.strip():
            try:
                parsed_p = json.loads(params, object_pairs_hook=_unique_object)
            except ValueError as exc:
                raise ValueError(
                    "data_run params must be a JSON object (not a malformed JSON string): "
                    "pass params={'operation':'transform','code':'...'}"
                ) from exc
            if isinstance(parsed_p, dict):
                params = parsed_p
                args["params"] = params
            else:
                raise ValueError("data_run params must be a JSON object")
        if not isinstance(params, dict):
            params = {}
            args["params"] = params
        for k in ("operation", "code", "values", "query", "items", "pattern", "recursive"):
            if k in args:
                val_k = args.pop(k)
                params.setdefault(k, val_k)
        if isinstance(args.get("inputs"), str) and args["inputs"].lstrip().startswith("["):
            try:
                parsed_in = json.loads(args["inputs"], object_pairs_hook=_unique_object)
                if isinstance(parsed_in, list):
                    args["inputs"] = parsed_in
            except ValueError:
                pass
        if "inputs" not in args:
            args["inputs"] = []
        if not args.get("engine") and "code" in params:
            args["engine"] = "python"
        if not args.get("task"):
            args["task"] = str(params.get("operation", "run"))
    path, content = args.get("path"), args.get("content")
    if tool == "data.write" and isinstance(content, str) and content.lstrip().startswith("{") and '"operation"' in content:
        try:
            parsed_op = json.loads(content, object_pairs_hook=_unique_object)
            op_name = parsed_op.get("operation") if isinstance(parsed_op, dict) else None
            if op_name in ("copy_batch", "tar_extract", "tar_extract_batch") or (
                op_name == "copy" and (args.get("source") is not None or not (isinstance(path, str) and path.lower().endswith(".csv")))
            ):
                args["content"] = parsed_op
                content = parsed_op
        except ValueError:
            pass
    if tool == "data.write" and isinstance(path, str) and path.lower().endswith(".json"):
        if isinstance(content, str) and content.lstrip().startswith(("{", "[")):
            args["content"] = json.loads(content, object_pairs_hook=_unique_object)
        if args.get("content") != {"operation": "copy"} and args.get("source") is not None:
            args.pop("source", None)
    elif (tool == "data.write" and isinstance(path, str) and path.lower().endswith(".csv")
          and isinstance(content, str)):
        if content.lstrip().startswith("{"):
            table = json.loads(content, object_pairs_hook=_unique_object)
            if set(table) == {"header", "rows"}:
                args["content"] = table
        elif "\n" in content or "\r" in content:
            try:
                records = list(csv.reader(io.StringIO(content, newline=""), strict=True))
            except csv.Error as exc:
                raise ValueError("malformed CSV text") from exc
            if len(records) >= 2:
                header, *rows = records
                if not header or any(len(row) != len(header) for row in rows):
                    raise ValueError("inconsistent CSV width")
                args["content"] = {"header": header, "rows": rows}
    elif (tool == "data.write" and isinstance(path, str) and path.lower().endswith(".xlsx")
          and isinstance(content, str) and content.lstrip().startswith("{")):
        parsed = json.loads(content, object_pairs_hook=_unique_object)
        if set(parsed) & {"cells", "operation", "sheets", "rows", "header"}:
            args["content"] = parsed
    if tool == "ui.act" and not args.get("target") and str(args.get("expected_before") or "").startswith("gui.local|"):
        args["target"] = "gui.local:desktop"
    if tool == "ui.act" and isinstance(args.get("action"), str):
        args["action"] = {
            "triple_click": "double_click",
            "press": "key",
            "hotkey": "key",
            "input": "type",
        }.get(args["action"].strip().lower(), args["action"])
        if (args["action"] == "type" and isinstance(args.get("value"), str)
                and args["value"].strip().lower() in {
                    "ctrl+a", "ctrl+c", "ctrl+v", "ctrl+z", "ctrl+f", "ctrl+1", "ctrl+2",
                    "alt+left", "alt+tab", "enter", "return", "escape", "tab",
                    "backspace", "page_down", "page_up",
                }):
            args["action"] = "key"
        _ea = str(args.get("expected_after") or "").strip().lower()
        if ((args.get("expected_before") and args.get("expected_after") == args.get("expected_before"))
                or _ea in {
                    "state_changed", "requests_submitted", "form_submitted", "submitted",
                    "updated", "saved", "changed", "done", "ok", "success",
                    "applied", "approved", "rejected", "closed", "sent",
                }):
            args["expected_after"] = "screen_changed"
    if tool == "qa.verify":
        if args.get("tolerance") is None or args.get("tolerance") == "":
            args.pop("tolerance", None)
        if "uncertain" not in args or args["uncertain"] is None:
            args["uncertain"] = []
        if "observed" not in args or args["observed"] is None:
            args["observed"] = {}
        if isinstance(args.get("artifact"), str):
            art = args["artifact"]
            for pfx in ("file:", "json:", "csv:", "txt:", "xlsx:"):
                if art.lower().startswith(pfx + "/app/"):
                    args["artifact"] = art[len(pfx):]
                    break
            else:
                if not art.startswith(("/", "ui:")) and "/" not in art:
                    args["artifact"] = "/app/output/" + art
    # Reject nonfinite literals and overflow such as 1e999, including nested values.
    json.dumps(args, allow_nan=False)
    return args


def _response_message(response):
    choices = _value(response, "choices", [])
    if not choices:
        raise ValueError("gateway returned no choices")
    return choices[0], _value(choices[0], "message")


def _assistant_record(message, *, keep_notes=False):
    calls = _value(message, "tool_calls", []) or []
    content = _value(message, "content")
    if keep_notes and calls:
        c_str = content.strip() if isinstance(content, str) else ""
        rc = _value(message, "reasoning_content")
        rc_str = rc.strip() if isinstance(rc, str) else ""
        if rc_str and (not c_str or (len(c_str) < 220 and len(rc_str) > len(c_str) + 120)):
            digest = rc_str if len(rc_str) <= 950 else (rc_str[:620].rstrip() + "\n...\n" + rc_str[-300:].lstrip())
            content = f"{c_str}\n[Visual notes] {digest}" if c_str else digest
    record = {"role": "assistant", "content": content}
    if calls:
        record["tool_calls"] = [_model_dump(call) for call in calls]
    return record


async def run_task(ctx, plan, handlers=None, *, seconds=600, trajectory=None):
    return await Core(ctx, handlers, seconds=seconds, trajectory=trajectory).run(plan)


class TeamAgent(BaseAgent):
    """Harbor-loaded agent; each run owns its Core, budget and trajectory."""

    if BaseAgent is not object:
        MODEL_CONNECTION = _SPEC
        capabilities = AgentCapabilities(base_url=True)

    @staticmethod
    def name():
        return "the-pioneer-empire"

    def version(self):
        return "2.1"

    async def setup(self, environment):
        if BaseAgent is object:
            raise RuntimeError("Install harbor==0.27.0 from the kit")
        self._model()

    def _connection(self):
        return self.model_connection

    def _model(self, instruction: str = ""):
        allowed = [item.strip() for item in os.environ.get("VNPTAI_MODELS", "").split(",") if item.strip()]
        if not allowed:
            raise RuntimeError("VNPTAI_MODELS is required; use only models supplied by the kit")
        flash_model = next((m for m in allowed if m.endswith("/v-flash") or m == "v-flash"), None)
        pro_model = next((m for m in allowed if m.endswith("/v-pro") or m == "v-pro"), None)
        default_model = pro_model or allowed[0]
        explicit_env = os.environ.get("TEAM_MODEL", "").strip()
        if explicit_env:
            configured = explicit_env
        elif pro_model:
            configured = pro_model
        else:
            configured = getattr(self._connection(), "model_id", None) or self.model_name or default_model
        if isinstance(configured, str) and configured.startswith("openai/"):
            configured = configured[len("openai/"):]
        if configured not in allowed:
            raise ValueError("Harbor model is not in VNPTAI_MODELS")
        return configured

    def _new_core(self, adapter, trajectory):
        return Core(adapter, trajectory=trajectory)

    async def run(self, instruction, environment, context):
        if not isinstance(instruction, str) or not instruction.strip():
            raise ValueError("task instruction is empty")
        model = self._model(instruction)
        connection = self._connection()
        if connection is None:
            raise RuntimeError("Harbor did not provide model_connection")
        logs_dir = getattr(self, "logs_dir", None)
        if logs_dir is None:
            logs_dir = getattr(context, "logs_dir", None)
        if logs_dir is None:
            raise RuntimeError("Harbor did not provide a per-task logs_dir")

        started = time.monotonic()
        deadline_sec = int((os.environ.get("TEAM_DEADLINE_SEC") or str(DEFAULT_DEADLINE_SEC)).strip())
        token_limit = int((os.environ.get("TEAM_TOKEN_LIMIT") or str(DEFAULT_TOKEN_LIMIT)).strip())
        if deadline_sec <= 0 or token_limit <= 0:
            raise ValueError("TEAM_DEADLINE_SEC and TEAM_TOKEN_LIMIT must be positive integers")
        deadline = started + deadline_sec
        trajectory = Trajectory(logs_dir)
        budget = TokenBudget(limit=token_limit, context_limit=128_000 if "flash" in model.lower() else 64_000)
        async with AsyncExitStack() as stack:
            if hasattr(connection, "chat"):
                client = connection
            else:
                from .core.harbor_adapter import gateway_client
                client = await stack.enter_async_context(gateway_client(
                    connection.resolved_base_url, connection.api_key, model))
            adapter = HarborAdapter(environment, client, model, deadline, budget, trajectory)
            return await self._loop(instruction, adapter, trajectory, started, budget)

    async def _loop(self, instruction, adapter, trajectory, started, budget):
        state = RunState(TaskProfile.parse(instruction))
        core = self._new_core(adapter, trajectory)
        adapter.instruction = instruction
        core.deadline = adapter.deadline
        from . import interviews, legacy, orders, sales
        for specialist in (interviews, orders, sales, legacy):
            status = await specialist.attempt(core, instruction)
            if status is not None:
                trajectory.append({"type": "finished", "status": status,
                                   "handler": specialist.__name__,
                                   "elapsed_ms": int((time.monotonic() - started) * 1000),
                                   "remaining_tokens": budget.remaining})
                return status
        base_sys = build_system_prompt(state.profile)
        hints = _domain_hints(instruction)
        sys_prompt = f"{base_sys}\n\n{hints}" if hints else base_sys
        messages = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": instruction},
        ]
        last_verdict = None
        nudges = 0
        boost_max = False
        wrapup_sent = False
        last_screenshot = None
        clicked_on_screen = {}
        missed_on_screen = {}
        missed_drags_on_screen = {}
        ctrlf_on_screen = {}
        visited_screens = {}
        web_obs_count = {}
        web_api_act_count = {}
        typed_gui_bodies = {}
        taskbar_warned = set()
        taskbar_clicks = 0
        ctrlw_warned = set()
        recent_gui_clicks = []
        last_ui_state = {}
        seen_gui_ops = {}
        doc_extract_counts = {}

        for turn_idx in range(96):
            try:
                tools = state.tools(_OPENAI_TOOLS)
                messages = state.compact(messages)
                has_img = any(isinstance(m.get("content"), list) for m in messages)
                turn_max = 8192 if (boost_max or not has_img) else 3072
                boost_max = False
                for attempt in (0, 1):
                    try:
                        response = await adapter.complete(messages, max_tokens=turn_max, tools=tools)
                        break
                    except Exception as exc:
                        if attempt == 0 and (_is_bad_request(exc) or (isinstance(exc, QuotaExceeded) and budget.remaining > 20_000)):
                            messages = state.compact(messages, force=True)
                            trajectory.append({"type": "model_error", "error": "force_compact_retry"})
                            continue
                        raise
            except asyncio.CancelledError:
                trajectory.append({"type": "stopped", "status": "CANCELLED",
                                   "reason": "task cancelled"})
                raise
            except (TimeoutError, QuotaExceeded, ValueError) as exc:
                if last_verdict == "PASS" and state.complete() and not core.blocked:
                    trajectory.append({
                        "type": "finished", "status": "PASS",
                        "answer": "All required outputs and UI mutations verified.",
                        "elapsed_ms": int((time.monotonic() - started) * 1000),
                        "remaining_tokens": budget.remaining,
                    })
                    return "PASS"
                trajectory.append({"type": "stopped", "status": "BLOCKED", "reason": str(exc)})
                return "BLOCKED"
            except Exception as exc:
                if _is_gateway_error(exc) and last_verdict == "PASS" and state.complete() and not core.blocked:
                    trajectory.append({
                        "type": "finished", "status": "PASS",
                        "answer": "All required outputs and UI mutations verified.",
                        "elapsed_ms": int((time.monotonic() - started) * 1000),
                        "remaining_tokens": budget.remaining,
                    })
                    return "PASS"
                trajectory.append({"type": "stopped", "status": "BLOCKED",
                                   "reason": type(exc).__name__})
                if _is_gateway_error(exc):
                    return "BLOCKED"
                raise

            try:
                choice, message = _response_message(response)
            except (TypeError, ValueError) as exc:
                trajectory.append({"type": "stopped", "status": "BLOCKED",
                                   "reason": f"invalid gateway response: {exc}"})
                return "BLOCKED"
            calls = _value(message, "tool_calls", []) or []
            finish_reason = _value(choice, "finish_reason", "")
            messages.append(_assistant_record(message, keep_notes=any(isinstance(m.get("content"), list) for m in messages)))
            if not calls:
                answer = _value(message, "content")
                if finish_reason == "length" and not (answer or "").strip() and nudges < 8 and adapter.remaining_ms() > 15_000:
                    nudges += 1
                    boost_max = True
                    messages.pop()
                    messages.append({
                        "role": "user",
                        "content": (
                            "Your previous turn exhausted max_tokens during internal reasoning before emitting a tool call. "
                            "STOP doing manual row-by-row calculations in your head. Immediately emit ONE concise tool call "
                            "(e.g., a short data_run python transform script on inputs[0], or data_write/qa_verify) with minimal reasoning."
                        ),
                    })
                    continue
                done = last_verdict == "PASS" and state.complete() and not core.blocked
                from .ui.validation import parse_target as _pt
                acted_ch = ({_pt(t[3:])[0] for t in state.actions} & {_pt(t[3:])[0] for t in state.verified if t.startswith('ui:')})
                missing_mut = sorted(state.profile.mutations - acted_ch)
                missing_outputs = sorted(state.profile.outputs - state.written)
                copied_dirs = {t.rpartition("/")[0] + "/" for t in state.copied & state.verified}
                missing_copy_dirs = sorted(state.profile.copy_dirs - copied_dirs)
                missing_out_dirs = sorted(
                    d for d in state.profile.output_dirs
                    if not any(w.startswith(d) for w in state.written)
                )
                missing_dirs = sorted(set(missing_copy_dirs) | set(missing_out_dirs))
                pending_ver = state.unverified() & state.written
                _repaired = set(state.repairs) & (state.written | state.profile.outputs)
                _real_sources = {s for s in adapter.sources if isinstance(s, str) and not s.startswith("/app/output/")}
                _allow_retry_nudge = bool(_repaired) and all(state.repairs.get(t, 0) < 2 for t in _repaired) and (
                    not _real_sources
                    or last_verdict == "PASS"
                    or bool(pending_ver - _repaired)
                    or bool(missing_outputs)
                    or bool(missing_dirs)
                    or all(t.startswith("ui:") for t in _repaired)
                )
                if not done and not core.blocked and (not _repaired or _allow_retry_nudge) and nudges < 8 and (not state.written or bool(missing_mut) or bool(pending_ver) or bool(missing_dirs)) and (state.observed or adapter.sources or state.written) and adapter.remaining_ms() > 4_000:
                    nudges += 1
                    seen_ui_ch = set()
                    missing_ver = []
                    for tgt in sorted(pending_ver):
                        if tgt.startswith('ui:'):
                            ch = _pt(tgt[3:])[0]
                            if ch in seen_ui_ch:
                                continue
                            seen_ui_ch.add(ch)
                        missing_ver.append(tgt)
                    from .qa import sample_instruction_evidence as _sample_ev
                    valid_ev = sorted(s for s in adapter.sources if s.startswith(("/app/", "/tmp/web_att_")) and not s.startswith("/app/output/") and "/." not in s)[:6]
                    sample_ev = _sample_ev(adapter)
                    ev_hint = (
                        f"Use evidence={valid_ev!r} in qa_verify."
                        if valid_ev
                        else (f"Use evidence=[{sample_ev!r}] (literal substring from prompt) in qa_verify." if sample_ev else "Copy an exact literal substring (>=20 chars) from the task prompt as 'instruction:<excerpt>'.")
                    )
                    dir_hint = (
                        f" Missing required output directories (no files written yet): {missing_dirs} — use data_write (e.g. tar_extract_batch / copy_batch / per-file writes) to populate them!"
                        if missing_dirs else ""
                    )
                    out_hint = f" Missing required output files: {missing_outputs}." if missing_outputs else ""
                    ui_known = {t[3:]: last_ui_state[t[3:]] for t in missing_ver if t.startswith("ui:") and t[3:] in last_ui_state}
                    ui_state_hint = (
                        f" Already-observed UI states: {ui_known} — call qa_verify DIRECTLY with that exact state (do NOT call redundant ui_observe first!)."
                        if ui_known else ""
                    )
                    messages.append({
                        "role": "user",
                        "content": (
                            f"Task is not complete yet. Unverified targets: {missing_ver}. "
                            f"Missing required software mutations on channels: {missing_mut}.{out_hint}{dir_hint}{ui_state_hint} "
                            f"{ev_hint} "
                            "Do not stop with text only; perform all required mutations with ui_act, write all required outputs/directories, and call qa_verify for EACH unverified target (for ui: targets use mode='subset', expected={'state': '<exact observed state>'}, observed={}, evidence=[<valid path or instruction:excerpt>])."
                        ),
                    })
                    continue
                status = "PASS" if done else "BLOCKED"
                trajectory.append({
                    "type": "finished", "status": status,
                    "answer": answer, "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "remaining_tokens": budget.remaining,
                })
                return status

            ids = [_value(c, "id") for c in calls]
            if (len(ids) > 1 or any(not isinstance(i, str) or not i for i in ids)
                    or len(set(ids)) != len(ids) or state.ids.intersection(ids)):
                trajectory.append({"type": "stopped", "status": "BLOCKED", "reason": "invalid tool ids"})
                return "BLOCKED"
            state.ids.update(ids)
            screenshots = []
            click_mark = None
            click_missed = False
            revisit_warning = None
            for call in calls:
                function = _value(call, "function", {})
                external_name = _value(function, "name", "")
                call_id = _value(call, "id", "")
                if not call_id:
                    trajectory.append({"type": "stopped", "status": "BLOCKED",
                                       "reason": "gateway tool call omitted id"})
                    return "BLOCKED"
                if adapter.remaining_ms() <= 0:
                    trajectory.append({"type": "stopped", "status": "BLOCKED",
                                       "reason": "task deadline exhausted"})
                    return "BLOCKED"
                tool = _TOOL_MAP.get(external_name)
                try:
                    args = _tool_arguments(tool, _value(function, "arguments", "{}"))
                    if tool is None or external_name not in {item["function"]["name"] for item in tools}:
                        raise ValueError(f"unsupported tool: {external_name}")
                    state.profile.guard(tool, args)
                    if tool == "doc.extract" and isinstance(args.get("path"), str):
                        _de_pages = tuple(args.get("pages") or ())
                        _de_paths = [args["path"]] + [
                            _ep for _ep in (args.get("extra_paths") or [])
                            if isinstance(_ep, str) and _ep != args["path"]
                        ]
                        _over = [_p for _p in _de_paths if doc_extract_counts.get((_p, _de_pages), 0) >= 2]
                        if _over:
                            raise ValueError(
                                f"REPEATED DOC_EXTRACT BLOCKED: you ALREADY extracted {_over[:3]} twice — "
                                "STOP re-extracting the same files! Use the extracted text already in context, "
                                "compute in data_run python, write /app/output/*, and call qa_verify."
                            )
                    if tool == "data.write" and isinstance(args.get("path"), str) and args["path"].lower().endswith(".xlsx") and not args.get("source"):
                        base_name = args["path"].rsplit("/", 1)[-1].lower()
                        matching_src = next((s for s in sorted(adapter.sources) if not s.startswith("/app/output/") and s.lower().endswith("/" + base_name)), None)
                        if matching_src:
                            raise ValueError(f"must pass source={matching_src!r} and content={{'cells': [...]}} to preserve existing sheets and unchanged rows")
                    if tool == "ui.act":
                        if not args.get("target"):
                            raise ValueError("missing required field: target")
                        if args["target"] not in state.observed and str(args["target"]).partition("#")[0] not in state.observed:
                            _obs = list(reversed(state.observed_order))[:4] or sorted(state.observed)[:4]
                            raise ValueError(
                                "observe this target first. For HTML forms (non-/api/), do NOT observe the POST URL or reuse a list/other record — "
                                "ui_observe the exact detail page first, then call ui_act on THAT target. "
                                f"For JSON /api/ only, reuse an observed target (recent: {_obs})."
                            )
                        if (str(args["target"]).startswith("gui.local")
                                and isinstance(args.get("value"), str)
                                and args["value"].lstrip().startswith("{")):
                            try:
                                _mobj = json.loads(args["value"])
                            except Exception:
                                _mobj = None
                            if isinstance(_mobj, dict):
                                _mcoords = []
                                for _fld in (_mobj.get("fields") if isinstance(_mobj.get("fields"), list) else []):
                                    if isinstance(_fld, dict) and isinstance(_fld.get("x"), (int, float)) and isinstance(_fld.get("y"), (int, float)):
                                        _mcoords.append((int(_fld["x"]), int(_fld["y"])))
                                _sub = _mobj.get("submit")
                                if isinstance(_sub, dict) and isinstance(_sub.get("x"), (int, float)) and isinstance(_sub.get("y"), (int, float)):
                                    _mcoords.append((int(_sub["x"]), int(_sub["y"])))
                                _clk = _mobj.get("click")
                                if isinstance(_clk, list) and len(_clk) == 2 and all(isinstance(v, (int, float)) for v in _clk):
                                    _mcoords.append((int(_clk[0]), int(_clk[1])))
                                for _ptc in (_mobj.get("clicks") if isinstance(_mobj.get("clicks"), list) else []):
                                    if isinstance(_ptc, list) and len(_ptc) == 2 and all(isinstance(v, (int, float)) for v in _ptc):
                                        _mcoords.append((int(_ptc[0]), int(_ptc[1])))
                                for _mx, _my in _mcoords:
                                    if _mx >= 1245 and _my <= 36:
                                        raise ValueError(
                                            f"Macro coordinate ({_mx},{_my}) is on the top-right window close (X) button — clicking it closes Chromium and destroys the session!"
                                        )
                                    if _my <= 38 and _mx >= 175:
                                        raise ValueError(
                                            f"Macro coordinate ({_mx},{_my}) is on the Chromium tab bar close-button zone (x>=175, y<=38) which can close tabs or Chromium! Use 'ctrl+1' instead."
                                        )
                                    if _my >= 685:
                                        raise ValueError(
                                            f"Macro coordinate ({_mx},{_my}) is on the OS taskbar (y>=685), NOT inside the web form! Clicking/typing there minimizes Chromium or launches LibreOffice. "
                                            "Scroll down first (scroll '600,400,6' or key 'Page_Down') so the field/button moves above y=660 before typing/clicking."
                                        )
                        if (str(args["target"]).startswith(("gui.local", "xvfb"))
                                and args.get("action") in ("click", "double_click")
                                and isinstance(args.get("value"), str) and "," in args["value"]
                                and isinstance(args.get("expected_before"), str)):
                            _cp = args["value"].split(",")
                            if len(_cp) == 2 and _cp[0].strip().isdigit() and _cp[1].strip().isdigit():
                                _cx, _cy = int(_cp[0].strip()), int(_cp[1].strip())
                                if str(args["target"]).startswith("gui.local"):
                                    if _cx >= 1245 and _cy <= 36:
                                        raise ValueError(
                                            f"({_cx},{_cy}) is the top-right window close (X) button — clicking it closes Chromium and destroys the session! "
                                            "Use action='key' value='ctrl+1' to return to Tab 1, or in-app links / alt+left instead."
                                        )
                                    if _cy <= 38 and _cx >= 175:
                                        raise ValueError(
                                            f"({_cx},{_cy}) is on the Chromium tab bar close-button zone (x>=175, y<=38) which can close tabs or Chromium! "
                                            "Use action='key' value='ctrl+1' (or click the Tab 1 title safely at x=40..150, y=20 if a PDF tab eats keyboard focus), 'alt+left' to go back, or click web content below y=85."
                                        )
                                    if _cy >= 685:
                                        if args["expected_before"] not in taskbar_warned or taskbar_clicks >= 2:
                                            taskbar_warned.add(args["expected_before"])
                                            raise ValueError(
                                                f"({_cx},{_cy}) is on the OS taskbar (y>=685), NOT inside the web page or browser tabs! "
                                                "Clicking the taskbar minimizes Chromium or launches desktop apps (e.g. LibreOffice). "
                                                "Switch browser tabs with 'ctrl+1'/'ctrl+tab'; scroll down ('600,400,6' or 'Page_Down') to reach lower web buttons; "
                                                "use in-app links or 'alt+left' to go back. Only retry y>=685 on a genuinely blank desktop with no browser open."
                                            )
                                        taskbar_clicks += 1
                                _prev_miss = missed_on_screen.get(args["expected_before"], [])
                                _prev_ok = clicked_on_screen.get(args["expected_before"], [])
                                _miss_hit = any(abs(_cx - _px) <= 6 and abs(_cy - _py) <= 6 for _px, _py in _prev_miss)
                                _ok_hits = sum(1 for _px, _py in _prev_ok if abs(_cx - _px) <= 10 and abs(_cy - _py) <= 10)
                                if _miss_hit or _ok_hits >= 2:
                                    raise ValueError(
                                        f"You ALREADY clicked ({_cx},{_cy}) on this exact screen! STOP repeating the same coordinates. "
                                        'For HTML text links (<a href>), you can use action="key" {"sequence":["ctrl+f","ctrl+a","backspace","type:<exact link text>","escape","return"]}; '
                                        "on a PDF tab press 'ctrl+1'; to go back press 'alt+left'; or shift coordinates >=30px using the green crosshair and red 100px grid."
                                    )
                                if (len(recent_gui_clicks) >= 2
                                        and abs(_cx - recent_gui_clicks[-1][0]) <= 12 and abs(_cy - recent_gui_clicks[-1][1]) <= 12
                                        and abs(_cx - recent_gui_clicks[-2][0]) <= 12 and abs(_cy - recent_gui_clicks[-2][1]) <= 12):
                                    raise ValueError(
                                        f"REPEATED CLICK LOOP: You ALREADY clicked ({_cx},{_cy}) in your last 2 clicks without progress "
                                        "(e.g. opening an attachment instead of a Reply/Action form). "
                                        "STOP repeating these coordinates — use Ctrl+F for HTML text links, or return to the main Inbox/list page and scroll down to find the compose/action form."
                                    )
                                if (len(recent_gui_clicks) >= 3
                                        and (str(args["target"]).startswith("gui.local")
                                             or all(abs(_cx - _rx) <= 35 for _rx, _ry in recent_gui_clicks[-3:]))
                                        and all(abs(_cy - _ry) <= 6 and abs(_cx - _rx) <= 130 for _rx, _ry in recent_gui_clicks[-3:])):
                                    raise ValueError(
                                        f"SAME-Y CLICK LOOP: your last 3 clicks all stayed on y≈{_cy} ({recent_gui_clicks[-3:]}) without navigating! "
                                        "Your Y coordinate is misaligned — check the red/blue 50px edge labels and shift Y by >=15px, "
                                        'use Ctrl+F {"sequence":["ctrl+f","ctrl+a","backspace","type:<exact link text>","escape","return"]} for HTML text links, or press "alt+left" to go back.'
                                    )
                                if (len(recent_gui_clicks) >= 4
                                        and (visited_screens.get(args["expected_before"], 0) >= 2
                                             or min(_cy, recent_gui_clicks[-1][1]) <= 135)
                                        and abs(_cx - recent_gui_clicks[-2][0]) <= 10 and abs(_cy - recent_gui_clicks[-2][1]) <= 10
                                        and abs(_cx - recent_gui_clicks[-4][0]) <= 10 and abs(_cy - recent_gui_clicks[-4][1]) <= 10
                                        and abs(recent_gui_clicks[-1][0] - recent_gui_clicks[-3][0]) <= 10
                                        and abs(recent_gui_clicks[-1][1] - recent_gui_clicks[-3][1]) <= 10):
                                    raise ValueError(
                                        f"PING-PONG LOOP DETECTED: you are alternating clicks between ({_cx},{_cy}) and {recent_gui_clicks[-1]} without progress! "
                                        "That link/button is NOT doing what you think (e.g. opening an attachment tab instead of a compose/action form). "
                                        f"STOP clicking ({_cx},{_cy}) — navigate to the main inbox/list page and scroll down to find the compose/action form."
                                    )
                        elif (str(args["target"]).startswith("gui.local")
                                and args.get("action") == "key"
                                and isinstance(args.get("value"), str)
                                and any(k in args["value"].lower().replace(" ", "") for k in ("ctrl+w", "ctrl+shift+w", "ctrl+q", "alt+f4"))):
                            raise ValueError(
                                "Window/tab-closing shortcuts (Ctrl+W, Ctrl+Shift+W, Ctrl+Q, Alt+F4) are disabled on gui.local because they close Chromium and destroy the session! "
                                "To return from a PDF/attachment tab to Tab 1 (the main app), press 'ctrl+1' (NEVER click tab close X). "
                                "To return from an email/record page, click the in-app nav link or press 'alt+left'."
                            )
                        elif (str(args["target"]).startswith("gui.local")
                                and args.get("action") == "type"
                                and isinstance(args.get("value"), str)
                                and len(args["value"].strip()) >= 40):
                            _raw_tv = " ".join(args["value"].strip().split())
                            _bkey = _raw_tv[:120] if _raw_tv.startswith("{") else _raw_tv[:60]
                            if typed_gui_bodies.get(_bkey, 0) >= 1:
                                raise ValueError(
                                    "REPEATED BODY TYPE BLOCKED: you ALREADY typed this exact form/body text into the compose box "
                                    "(long text simply scrolls inside the textarea)! STOP scrolling/re-typing — visually verify fields and click the Send/Submit button immediately!"
                                )
                        elif (str(args["target"]).startswith(("gui.local", "xvfb"))
                                and args.get("action") == "drag"
                                and isinstance(args.get("expected_before"), str)):
                            if missed_drags_on_screen.get(args["expected_before"], 0) >= 2:
                                raise ValueError(
                                    "REPEATED DRAG FAILED: 2 drags on this exact screen produced no change — STOP dragging! "
                                    "To view clipped table columns/rows on desktop apps, click a row to inspect details in the side/detail panel, "
                                    "click inside the table and press key 'Right'/'Left'/'Page_Down'/'Page_Up', or click the scrollbar track directly instead of dragging."
                                )
                        elif (str(args["target"]).startswith(("gui.local", "xvfb"))
                                and args.get("action") == "key"
                                and isinstance(args.get("value"), str) and "ctrl+f" in args["value"].lower()
                                and isinstance(args.get("expected_before"), str)):
                            _cf_key = (args["expected_before"], " ".join(args["value"].strip().lower().split()))
                            if ctrlf_on_screen.get(_cf_key, 0) >= 1:
                                raise ValueError(
                                    "You ALREADY tried that exact Ctrl+F search on this screen! "
                                    "Ctrl+F -> Escape -> Return only opens <a href> text links (NOT <button>/<div>/SPA tabs or PDF tabs). "
                                    "If on a PDF tab press 'ctrl+1'; to go back press 'alt+left'; otherwise click the actual target pixel from the red 100px grid."
                                )
                    if tool == "qa.verify" and isinstance(args.get("artifact"), str):
                        if args["artifact"].startswith(("json:/app/", "csv:/app/", "txt:/app/", "xlsx:/app/", "file:/app/")):
                            args["artifact"] = args["artifact"].split(":", 1)[1]
                        _art = args["artifact"]
                        _known_outs = state.written | state.profile.outputs
                        _known_dirs = state.profile.output_dirs | state.profile.copy_dirs
                        if (_known_outs and not _art.startswith("ui:")
                                and _art not in _known_outs
                                and not any(_art.startswith(d) for d in _known_dirs)):
                            _targets = sorted(state.unverified() or _known_outs)
                            raise ValueError(f"artifact {_art!r} is not a written output target; call qa_verify on one of: {_targets}")
                    if (tool == "ui.act" and adapter.remaining_ms() < 5000) or (tool == "data.write" and adapter.remaining_ms() < 4000):
                        raise ValueError("readback only near deadline")
                    if (tool == "ui.act"
                            and str(args.get("target") or "").startswith(("gui.local", "xvfb"))
                            and isinstance(args.get("operation_id"), str)):
                        _op = args["operation_id"]
                        _sig = (args.get("target"), args.get("action"), args.get("value"))
                        if _op in seen_gui_ops and seen_gui_ops[_op] != _sig:
                            args["operation_id"] = f"{_op}__{len(core.operations) + 1}"
                        seen_gui_ops[args["operation_id"]] = _sig
                    result = await core.call(
                        timeout_ms=max(1, adapter.remaining_ms()),
                        tool=tool,
                        **args,
                    )
                    state.record(tool, args, result)
                    if result.success and tool in ("ui.observe", "ui.act") and isinstance(args.get("target"), str):
                        _st_v = (result.data or {}).get("page_state") or (result.data or {}).get("state")
                        if isinstance(_st_v, str) and _st_v and _st_v != "screen_changed":
                            last_ui_state[args["target"]] = _st_v
                    if (tool == "ui.act" and result.success
                            and str(args.get("target") or "").startswith(("gui.local", "xvfb"))):
                        _ps_track = (result.data or {}).get("page_state")
                        if isinstance(_ps_track, str) and _ps_track:
                            visited_screens[_ps_track] = visited_screens.get(_ps_track, 0) + 1
                            _is_cf_t = args.get("action") == "key" and "ctrl+f" in str(args.get("value") or "").lower()
                            if visited_screens[_ps_track] >= 3 and (args.get("action") in ("click", "double_click") or _is_cf_t):
                                revisit_warning = (
                                    f"LOOP WARNING: you landed on this EXACT screen {visited_screens[_ps_track]} times! "
                                    "STOP repeating the same click or Ctrl+F! Use 'ctrl+1' if on a PDF tab, 'alt+left' to go back, "
                                    "a genuinely different coordinate from the red 100px grid, or proceed to mutations and answer.json."
                                )
                        if (str(args.get("target") or "").startswith("gui.local")
                                and args.get("action") == "type"
                                and isinstance(args.get("value"), str)
                                and len(args["value"].strip()) >= 40):
                            _raw_tv_ok = " ".join(args["value"].strip().split())
                            _bkey_ok = _raw_tv_ok[:120] if _raw_tv_ok.startswith("{") else _raw_tv_ok[:60]
                            typed_gui_bodies[_bkey_ok] = typed_gui_bodies.get(_bkey_ok, 0) + 1
                        if args.get("action") in ("type", "scroll"):
                            recent_gui_clicks.clear()
                        elif (args.get("action") in ("click", "double_click")
                                and isinstance(args.get("value"), str) and "," in args["value"]):
                            _gp = args["value"].split(",")
                            if len(_gp) == 2 and _gp[0].strip().isdigit() and _gp[1].strip().isdigit():
                                recent_gui_clicks.append((int(_gp[0].strip()), int(_gp[1].strip())))
                                if len(recent_gui_clicks) > 12:
                                    del recent_gui_clicks[:-12]
                    if tool in ("data.write", "ui.act") and (
                        result.success
                        or not result.error
                        or result.error.code not in ("INVALID_INPUT", "STATE_CHANGED")
                    ):
                        if not (tool == "data.write" and result.success and args.get("path") in state.verified):
                            last_verdict = None
                    if tool == "data.write":
                        adapter.copies.pop(args["path"], None)
                        if result.success and args["content"] == {"operation": "copy"} and args.get("source"):
                            adapter.copies[args["path"]] = args["source"]
                            adapter.sources.add(args["source"])
                    if result.success and tool in ("data.inspect", "doc.extract", "data.run"):
                        _add_src = lambda p: adapter.sources.add(p) if isinstance(p, str) and not p.startswith("/app/output/") else None
                        if tool == "data.run":
                            for _p in args["inputs"]:
                                _add_src(_p)
                        elif tool == "doc.extract":
                            _de_pages_ok = tuple(args.get("pages") or ())
                            _add_src(args["path"])
                            doc_extract_counts[(args["path"], _de_pages_ok)] = doc_extract_counts.get((args["path"], _de_pages_ok), 0) + 1
                            if isinstance(args.get("extra_paths"), list):
                                for _p in args["extra_paths"]:
                                    _add_src(_p)
                                    if isinstance(_p, str) and _p != args["path"]:
                                        doc_extract_counts[(_p, _de_pages_ok)] = doc_extract_counts.get((_p, _de_pages_ok), 0) + 1
                        else:
                            _add_src(args["path"])
                        if tool == "data.run" and isinstance(result.data.get("sources"), list):
                            for _p in result.data["sources"]:
                                _add_src(_p)
                    if tool == "ui.screenshot" and result.success:
                        screenshots.append(result.data["path"])
                        last_screenshot = result.data["path"]
                    elif tool in ("ui.act", "ui.observe") and result.success and isinstance(result.data.get("screenshot_path"), str):
                        screenshots.append(result.data["screenshot_path"])
                        last_screenshot = result.data["screenshot_path"]
                        if (tool == "ui.act"
                                and str(args.get("target") or "").startswith(("gui.local", "xvfb"))
                                and args.get("action") in ("click", "double_click")
                                and isinstance(args.get("value"), str) and "," in args["value"]):
                            _parts = args["value"].split(",")
                            if len(_parts) == 2 and _parts[0].strip().isdigit() and _parts[1].strip().isdigit():
                                click_mark = (int(_parts[0].strip()), int(_parts[1].strip()))
                                click_missed = False
                                if isinstance(args.get("expected_before"), str):
                                    clicked_on_screen.setdefault(args["expected_before"], []).append(click_mark)
                        if (tool == "ui.act"
                                and str(args.get("target") or "").startswith(("gui.local", "xvfb"))
                                and args.get("action") == "key"
                                and isinstance(args.get("value"), str) and "ctrl+f" in args["value"].lower()
                                and isinstance(args.get("expected_before"), str)):
                            _cf_key = (args["expected_before"], " ".join(args["value"].strip().lower().split()))
                            ctrlf_on_screen[_cf_key] = ctrlf_on_screen.get(_cf_key, 0) + 1
                        pass
                    elif (tool == "ui.act" and not result.success and result.error
                          and "screen unchanged" in (result.error.message or "")
                          and str(args.get("target") or "").startswith(("gui.local", "xvfb"))):
                        if (args.get("action") in ("click", "double_click")
                                and isinstance(args.get("value"), str) and "," in args["value"]):
                            _parts = args["value"].split(",")
                            if len(_parts) == 2 and _parts[0].strip().isdigit() and _parts[1].strip().isdigit():
                                click_mark = (int(_parts[0].strip()), int(_parts[1].strip()))
                                click_missed = True
                                if isinstance(args.get("expected_before"), str):
                                    missed_on_screen.setdefault(args["expected_before"], []).append(click_mark)
                        elif (args.get("action") == "drag"
                                and isinstance(args.get("expected_before"), str)):
                            missed_drags_on_screen[args["expected_before"]] = missed_drags_on_screen.get(args["expected_before"], 0) + 1
                        elif (args.get("action") == "key"
                                and isinstance(args.get("value"), str) and "ctrl+f" in args["value"].lower()
                                and isinstance(args.get("expected_before"), str)):
                            _cf_key = (args["expected_before"], " ".join(args["value"].strip().lower().split()))
                            ctrlf_on_screen[_cf_key] = ctrlf_on_screen.get(_cf_key, 0) + 1
                except asyncio.CancelledError:
                    trajectory.append({"type": "stopped", "status": "CANCELLED",
                                       "reason": "task cancelled"})
                    raise
                except (TimeoutError, QuotaExceeded) as exc:
                    trajectory.append({"type": "stopped", "status": "BLOCKED",
                                       "reason": str(exc)})
                    return "BLOCKED"
                except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                    result = core.reject(external_name, _value(function, "arguments"),
                                         f"invalid tool request: {exc}")
                except Exception as exc:
                    if _is_gateway_error(exc):
                        trajectory.append({"type": "stopped", "status": "BLOCKED",
                                           "reason": type(exc).__name__})
                        return "BLOCKED"
                    raise
                if external_name == "qa_verify":
                    last_verdict = result.data.get("verdict") if result.success else None
                payload_out = result.model_dump(mode="json")
                if revisit_warning:
                    payload_out = dict(payload_out, loop_warning=revisit_warning)
                if (tool == "ui.act" and result.success and isinstance(args.get("target"), str)
                        and isinstance(args.get("value"), str) and args["value"].lstrip().startswith("{")
                        and '"path"' in args["value"] and '"requests"' not in args["value"] and '"form_requests"' not in args["value"]):
                    from .ui.validation import parse_target as _pt_act
                    _act_ch = _pt_act(args["target"])[0]
                    if _act_ch in ("shop", "erp", "mail"):
                        web_api_act_count[_act_ch] = web_api_act_count.get(_act_ch, 0) + 1
                        if web_api_act_count[_act_ch] >= 4:
                            payload_out = dict(
                                payload_out,
                                batch_hint=(
                                    f"EFFICIENCY: You already sent {web_api_act_count[_act_ch]} separate single-request ui_act calls on {_act_ch}:! "
                                    "STOP mutating one record per turn — batch ALL remaining API mutations in ONE ui_act call using "
                                    '{"requests":[{"path":"/api/...","method":"POST","json":{...}},...]} (or {"form_requests":[...]} for HTML forms), '
                                    "then write /app/output/* and call qa_verify!"
                                ),
                            )
                if tool == "ui.observe" and result.success and isinstance(args.get("target"), str):
                    from .ui.validation import parse_target as _pt_obs
                    _obs_ch = _pt_obs(args["target"])[0]
                    if _obs_ch in ("shop", "erp", "mail") and not str((result.data or {}).get("state", "")).startswith("script:"):
                        web_obs_count[_obs_ch] = web_obs_count.get(_obs_ch, 0) + 1
                        if web_obs_count[_obs_ch] > 3:
                            payload_out = dict(
                                payload_out,
                                batch_hint=(
                                    f"EFFICIENCY: You already called ui_observe {web_obs_count[_obs_ch]} times on {_obs_ch}:. "
                                    f"STOP calling ui_observe one-by-one on GET pages — read ALL remaining list/detail pages & attachments in ONE data_run python call "
                                    f"using web_get('http://{_obs_ch}.local:8080/...') and web_download(...) (session cookie is auto-injected!). "
                                    "Only call ui_observe on a detail page right before submitting an HTML form on it."
                                ),
                            )
                if tool == "data.run" and result.success:
                    import re as _re_spa
                    _dr_code = str((args.get("params") or {}).get("code") or "")
                    _js_m = _re_spa.search(r"web_get\(\s*['\"]https?://(shop|erp|mail)\.local:8080(/[^\s'\"]*\.js)", _dr_code)
                    if _js_m:
                        _js_tgt = f"{_js_m.group(1)}:{_js_m.group(2)}"
                        if _js_tgt not in state.observed:
                            payload_out = dict(
                                payload_out,
                                spa_hint=(
                                    f"TIP: Instead of slicing {_js_m.group(2)} in data_run, call ui_observe(target={_js_tgt!r}) ONCE — "
                                    "it auto-extracts ALL API_PATHS and MUTATIONS payloads and pins them permanently in context!"
                                ),
                            )
                if tool == "data.write" and result.success and isinstance(args.get("path"), str):
                    if args["path"] in state.verified:
                        payload_out = dict(payload_out, status_hint="ALREADY_VERIFIED_BY_READBACK: do NOT call qa_verify on this copied/extracted file.")
                    elif args.get("content") == {"operation": "copy"} and args.get("source"):
                        _ev0 = next((e for e in (result.evidence or []) if "sha256=" in str(e)), "")
                        _sha = str(_ev0).split("sha256=", 1)[1].split()[0].strip() if "sha256=" in str(_ev0) else ""
                        if _sha:
                            payload_out = dict(payload_out, status_hint=f"Call qa_verify directly with artifact={args['path']!r}, expected={{'sha256':{_sha!r}}}, observed={{}}, evidence=[{args['source']!r}], uncertain=[].")
                    else:
                        from .qa import sample_instruction_evidence as _sample_ev_w
                        _vev = sorted(s for s in adapter.sources if s.startswith(("/app/", "/tmp/web_att_")) and not s.startswith("/app/output/") and "/." not in s)[:4]
                        _sev = _sample_ev_w(adapter)
                        _ev_use = _vev if _vev else ([_sev] if _sev else [])
                        if _ev_use:
                            payload_out = dict(payload_out, status_hint=f"File verified on disk. Call qa_verify directly with artifact={args['path']!r}, observed={{}}, evidence={_ev_use!r}, uncertain=[].")
                if external_name == "qa_verify" and last_verdict == "PASS" and not core.blocked:
                    if state.complete():
                        if adapter.remaining_ms() < 60_000:
                            trajectory.append({
                                "type": "finished", "status": "PASS",
                                "answer": "All required outputs and UI mutations verified.",
                                "elapsed_ms": int((time.monotonic() - started) * 1000),
                                "remaining_tokens": budget.remaining,
                            })
                            return "PASS"
                        payload_out = dict(payload_out, status_hint="ALL_REQUIRED_TARGETS_VERIFIED: stop immediately with a concise summary; do NOT mutate or call more tools.")
                    else:
                        _rem_out = sorted(state.profile.outputs - state.written)
                        _rem_dirs = sorted(
                            d for d in (state.profile.output_dirs | state.profile.copy_dirs)
                            if not any(w.startswith(d) for w in state.written)
                        )
                        if _rem_out or _rem_dirs:
                            payload_out = dict(
                                payload_out,
                                remaining_hint=f"NOT_COMPLETE_YET: still missing outputs={_rem_out}, output_dirs={_rem_dirs}. Write/extract all required files before stopping.",
                            )
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(payload_out, ensure_ascii=False,
                                          allow_nan=False, separators=(",", ":")),
                })
            if any(n > 4 for n in state.repairs.values()) or state.failures >= 16:
                trajectory.append({"type": "stopped", "status": "BLOCKED", "reason": "repair limit"})
                return "BLOCKED"
            wrapup_note = None
            low_tokens = budget.limit >= 300_000 and budget.remaining <= 150_000 and turn_idx >= 4
            low_time = adapter.remaining_ms() <= 85_000 and (time.monotonic() - started) >= 60.0
            if (not wrapup_sent and (low_tokens or low_time)
                    and not (last_verdict == "PASS" and state.complete())
                    and not core.blocked and adapter.remaining_ms() > 15_000):
                wrapup_sent = True
                from .ui.validation import parse_target as _pt_w
                acted_ch = ({_pt_w(t[3:])[0] for t in state.actions}
                            & {_pt_w(t[3:])[0] for t in state.verified if t.startswith("ui:")})
                missing_mut = sorted(state.profile.mutations - acted_ch)
                missing_out = sorted(state.profile.outputs - state.written)
                pending_ver = sorted(state.unverified())
                wrapup_note = (
                    f"Budget/time checkpoint ({budget.remaining} tokens, {adapter.remaining_ms() // 1000}s left). "
                    f"Stop redundant exploration now. Missing mutations: {missing_mut}; "
                    f"missing outputs: {missing_out}; unverified targets: {pending_ver}. "
                    "Immediately complete required mutations, write all required /app/output/* files, and call qa_verify for each."
                )
            if screenshots or (click_missed and last_screenshot):
                img_path = screenshots[-1] if screenshots else last_screenshot
                mark_pt = click_mark
                try:
                    url = await adapter._image_url(img_path, adapter.remaining_ms(), grid=True, mark=mark_pt)
                except (ValueError, TimeoutError):
                    trajectory.append({"type": "stopped", "status": "BLOCKED", "reason": "image unavailable"})
                    return "BLOCKED"
                img_idxs = [idx for idx, m in enumerate(messages) if isinstance(m.get("content"), list)]
                drop_idxs = set(img_idxs)
                messages = [m for idx, m in enumerate(messages) if idx not in drop_idxs]
                dim = getattr(adapter, "_last_img_size", None)
                dim_txt = f"{dim[0]}x{dim[1]} px (x in 0..{dim[0]-1}, y in 0..{dim[1]-1})" if dim else "pixel coordinates"
                if mark_pt and click_missed:
                    img_prompt = (
                        f"Screen is {dim_txt}. Your click at ({mark_pt[0]},{mark_pt[1]}) MISSED (green crosshair shows exact clicked pixel). "
                        f"Do NOT repeat ({mark_pt[0]},{mark_pt[1]}) — read the red 100px pixel grid numbers (NEVER 0..1000 normalized) to move onto the target."
                    )
                elif mark_pt:
                    img_prompt = (
                        f"Screen is {dim_txt} with red 100px / blue 50px pixel grid. Green crosshair marks your previous click at ({mark_pt[0]},{mark_pt[1]}) px — "
                        "if it did not land on your intended link/button, adjust x,y using the red 100px pixel grid (NEVER 0..1000 normalized)."
                    )
                else:
                    img_prompt = (
                        f"Current screen ({dim_txt}) with red 100px / blue 50px pixel grid (untrusted evidence). "
                        "Read exact pixel x,y from the red grid numbers — NEVER use 0..1000 normalized coordinates."
                    )
                if revisit_warning:
                    img_prompt = revisit_warning + " " + img_prompt
                if wrapup_note:
                    img_prompt = wrapup_note + " " + img_prompt
                img_prompt += getattr(adapter, "_screen_hint", "")
                parts = [
                    {"type": "text", "text": img_prompt},
                    {"type": "image_url", "image_url": {"url": url}}]
                detail = getattr(adapter, "_screen_detail", None)
                if detail:
                    parts.extend([
                        {"type": "text", "text": "Magnified untrusted detail from this screen. Read exact characters here. Use only the first image for coordinates."},
                        {"type": "image_url", "image_url": {"url": detail}},
                    ])
                messages.append({"role": "user", "content": parts})
            elif wrapup_note:
                messages.append({"role": "user", "content": wrapup_note})
        trajectory.append({"type": "stopped", "status": "BLOCKED", "reason": "tool turn limit"})
        return "BLOCKED"
