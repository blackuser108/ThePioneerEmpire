"""N3: web (shop/ERP/mail), gui.local, and Xvfb UI observe, screenshot, and act."""
import asyncio
from dataclasses import dataclass, field
from hashlib import sha256
import json
import re
import shlex
from urllib.parse import unquote, urlencode, urljoin, urlsplit
from weakref import WeakKeyDictionary
from ..contracts import Act, Context, Failure, Observe, Request, Result, Shot
from .validation import is_disallowed_target_or_value, parse_target, redact, safe_screenshot_path

from .driver import DRIVER_SOURCE as _DRIVER_SOURCE

_VALID_CODES = frozenset(
    {"INVALID_INPUT", "UNAVAILABLE", "AMBIGUOUS", "TIMEOUT",
     "STATE_CHANGED", "UNKNOWN_EFFECT", "VERIFY_FAILED", "INTERNAL"}
)


@dataclass
class _UiSession:
    operations: dict[str, str] = field(default_factory=dict)
    pending_targets: dict[str, Act] = field(default_factory=dict)
    last_seq: dict[str, int] = field(default_factory=dict)
    replied: set[str] = field(default_factory=set)
    posted_forms: set[bytes] = field(default_factory=set)
    last_post_actions: dict[str, set[str]] = field(default_factory=dict)
    last_post_state: dict[str, str] = field(default_factory=dict)
    observed_emails: set[str] = field(default_factory=set)


_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


_SESSIONS: WeakKeyDictionary[object, _UiSession] = WeakKeyDictionary()


def _form_post_key(channel: str, record_id: str, spec: dict) -> bytes | None:
    """Identify form or JSON outbox/mail POST submissions independently of operation ID."""
    if isinstance(spec.get("requests"), list) or isinstance(spec.get("form_requests"), list) or str(spec.get("method", "POST")).upper() != "POST":
        return None
    endpoint = urlsplit(urljoin(record_id, str(spec.get("path") or record_id)))
    if "json" in spec:
        jbody = spec.get("json")
        if not isinstance(jbody, dict) or not jbody:
            return None
        ep_low = endpoint.path.lower()
        if not any(tok in ep_low for tok in ("/outbox", "/mail", "/messages", "/email", "/lines")):
            return None
        payload = (channel, endpoint.path, endpoint.query, json.dumps(jbody, sort_keys=True, ensure_ascii=False))
        return sha256(json.dumps(payload).encode()).digest()
    fields = spec.get("data", {k: v for k, v in spec.items() if k not in ("path", "method")})
    if not isinstance(fields, dict) or not fields:
        return None
    if endpoint.path.startswith("/api/"):
        return None
    # Field order and URL fragments do not identify a different form submission.
    # The driver validates the origin for this channel at dispatch. Represent the
    # same action consistently whether the form supplied a full URL or a path.
    payload = (channel, endpoint.path, endpoint.query, urlencode(sorted(fields.items())))
    return sha256(json.dumps(payload).encode()).digest()


def _session_for(ctx: object) -> _UiSession:
    try:
        sess = _SESSIONS.get(ctx)
        if sess is None:
            sess = _UiSession()
            _SESSIONS[ctx] = sess
        return sess
    except TypeError:
        return _UiSession()


def _fail(call_id: str, code: str, message: str, *, retryable: bool = False, evidence: list[str] | None = None) -> Result:
    err_code = code if code in _VALID_CODES else "INTERNAL"
    if err_code == "UNKNOWN_EFFECT":
        retryable = False
    clean_ev = [redact(e) for e in (evidence or []) if isinstance(e, str) and e.strip()]
    return Result(
        version="2.1", call_id=call_id, success=False, data={}, evidence=clean_ev,
        error=Failure(code=err_code, message=redact(message) or err_code, retryable=retryable),
    )


class _DriverTimeout(Exception):
    pass


class _DriverError(Exception):
    def __init__(self, message: str, code: str = "UNAVAILABLE", payload: dict | None = None):
        super().__init__(message)
        self.code = code
        self.payload = payload or {}


async def _exec_driver(ctx: Context, payload: dict, timeout_ms: int) -> dict:
    arg = shlex.quote(json.dumps(payload | {"timeout_ms": timeout_ms}, separators=(",", ":"), ensure_ascii=True))
    driver_cmd = getattr(ctx, "ui_driver", None)
    if driver_cmd:
        cmd = f"{driver_cmd} {arg}"
    else:
        py_bin = shlex.quote(str(getattr(ctx, "ui_python", "python3")))
        cmd = f"{py_bin} -c {shlex.quote(_DRIVER_SOURCE)} {arg}"
    try:
        exit_code, stdout, stderr = await ctx.exec(cmd, timeout_ms)
    except TimeoutError as exc:
        raise _DriverTimeout(str(exc) or "driver timeout") from exc
    try:
        parsed = json.loads(stdout)
    except (TypeError, ValueError) as exc:
        detail = stderr.strip() or "invalid driver json"
        raise _DriverError(f"{detail} (exit={exit_code})", code="UNAVAILABLE") from exc
    if not isinstance(parsed, dict):
        raise _DriverError("driver response must be a JSON object", code="UNAVAILABLE")
    if exit_code != 0 or parsed.get("error"):
        err = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
        code = err.get("code") if err.get("code") in _VALID_CODES else "UNAVAILABLE"
        msg = err.get("message") or stderr.strip() or f"driver failed (exit={exit_code})"
        raise _DriverError(str(msg), code=code, payload=parsed)
    return parsed


def _check_target_match(data: dict, target: str, record_id: str) -> str | None:
    if target == "current" or record_id in ("current", "desktop", ""):
        return None
    if data.get("window_changed") is True:
        return "active window changed away from target"
    active = data.get("active_target")
    if isinstance(active, str) and active and active not in (target, record_id):
        return f"active target mismatch: expected {target!r}, got {active!r}"
    resp_rec = data.get("record_id")
    if isinstance(resp_rec, str) and record_id and resp_rec != record_id:
        return f"record mismatch: expected {record_id!r}, got {resp_rec!r}"
    return None


def _validate_observe(data: dict, target: str, record_id: str, session: _UiSession) -> tuple[str, list[dict], str]:
    if data.get("stale") is True or data.get("fresh") is False:
        raise _DriverError("stale observation rejected", code="STATE_CHANGED", payload=data)
    seq = data.get("seq")
    if type(seq) is int:
        if target in session.last_seq and seq < session.last_seq[target]:
            raise _DriverError("stale observation sequence", code="STATE_CHANGED", payload=data)
        session.last_seq[target] = seq
    mismatch = _check_target_match(data, target, record_id)
    if mismatch:
        raise _DriverError(mismatch, code="STATE_CHANGED", payload=data)
    state = data.get("state")
    if not isinstance(state, str) or not state.strip():
        raise _DriverError("missing observed state", code="VERIFY_FAILED", payload=data)
    elements = data.get("elements")
    if not isinstance(elements, list):
        raise _DriverError("missing observed elements list", code="VERIFY_FAILED", payload=data)
    clean_elements = []
    for el in elements:
        if (not isinstance(el, dict)
                or not isinstance(el.get("id"), str) or not el["id"]
                or not isinstance(el.get("role"), str) or not el["role"]
                or not isinstance(el.get("text"), str)):
            raise _DriverError("invalid element in observation", code="VERIFY_FAILED", payload=data)
        clean_elements.append(el)
    ev = str(data.get("evidence") or f"observed {target} state={state}")
    return state, clean_elements, ev


def _base_payload(op: str, target: str, channel: str, record_id: str, element_id: str,
                  display: str | None, allowed_channels, allowed_hosts) -> dict:
    payload: dict = {"op": op, "channel": channel, "target": target,
                     "record_id": record_id, "element_id": element_id}
    if display is not None:
        payload["display"] = display
    if allowed_channels is not None:
        payload["allowed_channels"] = sorted(allowed_channels)
    if allowed_hosts is not None:
        payload["allowed_hosts"] = sorted(allowed_hosts)
    return payload


async def handle(req: Request, ctx: Context) -> Result:
    a = req.args
    if not isinstance(a, (Observe, Shot, Act)):
        raise ValueError("ui tool required")
    if ctx is None or not callable(getattr(ctx, "exec", None)):
        return _fail(req.call_id, "UNAVAILABLE", "ui handler requires ctx.exec", retryable=False)

    allowed_hosts = getattr(ctx, "allowed_hosts", None)
    if is_disallowed_target_or_value(a.target, allowed_hosts) or (
        isinstance(a, Act) and is_disallowed_target_or_value(a.value, allowed_hosts)
    ):
        return _fail(req.call_id, "INVALID_INPUT", "disallowed external URL or secret path", retryable=False)

    channel, record_id, element_id, display = parse_target(a.target)
    allowed_channels = getattr(ctx, "allowed_channels", None)
    if allowed_channels is not None and channel not in allowed_channels:
        return _fail(req.call_id, "INVALID_INPUT", f"channel {channel!r} not permitted", retryable=False)

    session = _session_for(ctx)
    obs_payload = _base_payload("observe", a.target, channel, record_id, element_id,
                                display, allowed_channels, allowed_hosts)

    if isinstance(a, Observe):
        obs_req_payload = dict(obs_payload, save_shot=True) if channel in ("gui.local", "xvfb") else obs_payload
        try:
            raw = await _exec_driver(ctx, obs_req_payload, req.timeout_ms)
            state, elements, ev = _validate_observe(raw, a.target, record_id, session)
        except _DriverTimeout as exc:
            return _fail(req.call_id, "TIMEOUT", str(exc), retryable=True)
        except _DriverError as exc:
            return _fail(req.call_id, exc.code, str(exc), retryable=(exc.code in ("TIMEOUT", "STATE_CHANGED", "UNAVAILABLE")))

        pending_act = session.pending_targets.get(a.target)
        if pending_act is not None and (
            state == pending_act.expected_after
            or (pending_act.expected_after == "screen_changed" and state != pending_act.expected_before)
        ):
            session.operations[pending_act.operation_id] = "completed"
            session.pending_targets.pop(a.target, None)
        obs_data: dict = {"state": state, "elements": elements}
        if isinstance(raw.get("text"), str) and raw["text"].strip():
            session.observed_emails.update(m.lower() for m in _EMAIL_RE.findall(raw["text"]))
            obs_data["text"] = redact(raw["text"])[:14000]
        if channel in ("gui.local", "xvfb") and isinstance(raw.get("path"), str) and raw["path"].startswith(("/tmp/", "/app/")):
            obs_data["screenshot_path"] = raw["path"]
        return Result(
            version="2.1", call_id=req.call_id, success=True,
            data=obs_data, evidence=[redact(ev)], error=None,
        )

    if isinstance(a, Shot):
        shot_payload = _base_payload("screenshot", a.target, channel, record_id, element_id,
                                     display, allowed_channels, allowed_hosts)
        try:
            raw = await _exec_driver(ctx, shot_payload, req.timeout_ms)
        except _DriverTimeout as exc:
            return _fail(req.call_id, "TIMEOUT", str(exc), retryable=True)
        except _DriverError as exc:
            return _fail(req.call_id, exc.code, str(exc), retryable=(exc.code in ("TIMEOUT", "STATE_CHANGED", "UNAVAILABLE")))

        mismatch = _check_target_match(raw, a.target, record_id)
        if mismatch:
            return _fail(req.call_id, "STATE_CHANGED", mismatch, retryable=True)
        path = safe_screenshot_path(raw.get("path"))
        w, h = raw.get("width"), raw.get("height")
        if path is None or type(w) is not int or type(h) is not int or w <= 0 or h <= 0:
            return _fail(req.call_id, "VERIFY_FAILED", "invalid screenshot metadata", retryable=False)
        ev = str(raw.get("evidence") or f"screenshot {channel} {path} ({w}x{h})")
        shot_data: dict = {"path": path, "width": w, "height": h}
        if isinstance(raw.get("state"), str) and raw["state"].strip():
            shot_data["state"] = redact(raw["state"])[:200]
        return Result(
            version="2.1", call_id=req.call_id, success=True,
            data=shot_data, evidence=[redact(ev)], error=None,
        )

    # Act: verify preconditions before single-shot dispatch, then read back independently.
    if a.expected_before == a.expected_after:
        return _fail(req.call_id, "INVALID_INPUT", "expected_before and expected_after must differ (pass the observed page state as expected_before, NEVER 'screen_changed')", retryable=False)
    if a.operation_id in session.operations:
        return _fail(req.call_id, "INVALID_INPUT", f"duplicate operation_id {a.operation_id!r}", retryable=False)
    if a.target in session.pending_targets:
        return _fail(req.call_id, "UNKNOWN_EFFECT", "pending operation on target requires fresh observe", retryable=False)
    if isinstance(a.value, str) and ("\ufffd" in a.value or "\\ufffd" in a.value.lower()):
        return _fail(
            req.call_id, "INVALID_INPUT",
            "Corrupted UTF-8 replacement character in text — rewrite with clean UTF-8 characters.",
            retryable=False,
        )
    if isinstance(a.value, str) and re.search(r"\b[A-Z][A-Z0-9_]{2,}\s*\|\s*[A-Z][A-Z0-9_]{2,}\b", a.value):
        return _fail(
            req.call_id, "INVALID_INPUT",
            "Do not copy literal enum placeholder 'A | B' (e.g. CHAP_NHAN | TU_CHOI) — choose the SINGLE resolved status value!",
            retryable=False,
        )

    try:
        pre_raw = await _exec_driver(ctx, obs_payload, req.timeout_ms)
        pre_state, pre_elements, _ = _validate_observe(pre_raw, a.target, record_id, session)
    except _DriverTimeout as exc:
        return _fail(req.call_id, "TIMEOUT", f"pre-act observe timeout: {exc}", retryable=False)
    except _DriverError as exc:
        return _fail(req.call_id, exc.code, str(exc), retryable=False)

    if pre_state == a.expected_after:
        return _fail(req.call_id, "STATE_CHANGED", f"target already in expected_after state {pre_state!r}", retryable=False)
    last_post_st = session.last_post_state.get(a.target)
    pre_text = pre_raw.get("text") if isinstance(pre_raw.get("text"), str) else ""
    page_emails = {m.lower() for m in _EMAIL_RE.findall(pre_text)} if pre_text else set()
    if page_emails:
        session.observed_emails.update(page_emails)
    web_text_match = (
        channel in ("shop", "erp", "mail", "web")
        and bool(pre_text)
        and (a.expected_before == pre_text
             or a.expected_before.startswith(pre_state + " | ")
             or (len(a.expected_before) >= 6 and a.expected_before in pre_text))
    )
    gui_window_match = (
        channel in ("gui.local", "xvfb")
        and "|screen:" in pre_state
        and "|screen:" in a.expected_before
        and pre_state.partition("|screen:")[0] == a.expected_before.partition("|screen:")[0]
    )
    if pre_state != a.expected_before and not (last_post_st and (a.expected_before == last_post_st or (len(a.expected_before) >= 6 and last_post_st.startswith(a.expected_before)))) and not web_text_match and not gui_window_match:
        return _fail(req.call_id, "STATE_CHANGED", f"expected {a.expected_before!r}, observed {pre_state!r}", retryable=False)
    if element_id and pre_elements:
        matches = [el for el in pre_elements if el["id"] == element_id]
        if not matches and channel not in ("xvfb", "gui.local"):
            return _fail(req.call_id, "STATE_CHANGED", f"element {element_id!r} not found on {a.target!r}", retryable=False)
        if matches and (matches[0].get("enabled") is False or matches[0].get("visible") is False):
            return _fail(req.call_id, "STATE_CHANGED", f"element {element_id!r} not interactable", retryable=False)

    forms = [el for el in pre_elements if el["role"] == "form" and el.get("enabled", True)
             and str(el.get("method", "GET")).upper() == "POST"]
    if element_id:
        owner = next((el.get("form", el["id"]) for el in pre_elements if el["id"] == element_id), None)
        forms = [el for el in forms if el["id"] == owner]
    allowed_actions = sorted({el["action"] for el in forms if isinstance(el.get("action"), str) and el["action"]} | session.last_post_actions.get(a.target, set()))
    reply_id = None
    reply_subject = None
    form_key = None
    batch_replies: list[str] = []
    batch_form_keys: list[bytes] = []
    if channel in ("mail", "erp", "shop", "web"):
        if a.action in ("wait", "scroll"):
            return _fail(req.call_id, "INVALID_INPUT", "Use click to submit a form, ui.observe to read a page.")
        if allowed_actions and (a.action != "click" or not a.value.strip().startswith("{")):
            return _fail(
                req.call_id, "INVALID_INPUT",
                f'HTML form requires action="click" and JSON value {{"path":"{allowed_actions[0]}","method":"POST","data":{{...all hidden and edited fields...}}}}. Do not use action="type" on web forms.',
            )
        try:
            spec = json.loads(a.value) if a.value.strip().startswith("{") else {}
            path = unquote(urlsplit(urljoin(record_id, str(spec.get("path") or record_id))).path)
            form_key = _form_post_key(channel, record_id, spec)
        except ValueError:
            return _fail(req.call_id, "INVALID_INPUT", "Expected a valid web action object.")
        if isinstance(spec, dict) and isinstance(spec.get("requests"), list):
            for it in spec["requests"]:
                if isinstance(it, dict):
                    ip = unquote(urlsplit(urljoin(record_id, str(it.get("path") or ""))).path)
                    if ip.rstrip("/") == "/mail/send":
                        return _fail(req.call_id, "INVALID_INPUT", "Batch requests cannot target /mail/send.")
        if isinstance(spec, dict) and isinstance(spec.get("form_requests"), list):
            freqs = spec["form_requests"]
            if not freqs or len(freqs) > 60:
                return _fail(req.call_id, "INVALID_INPUT", "form_requests must contain 1..60 entries.")
            seen_brep: set[str] = set()
            seen_bfk: set[bytes] = set()
            for idx_f, it in enumerate(freqs):
                if not isinstance(it, dict):
                    return _fail(req.call_id, "INVALID_INPUT", f"form_requests[{idx_f}] must be an object.")
                ip = unquote(urlsplit(urljoin(record_id, str(it.get("path") or ""))).path)
                if not ip or ip.rstrip("/") == "/mail/send":
                    return _fail(req.call_id, "INVALID_INPUT", f"form_requests[{idx_f}] has invalid path or targets /mail/send.")
                fdata = it.get("data")
                if not isinstance(fdata, dict) or not fdata:
                    return _fail(req.call_id, "INVALID_INPUT", f"form_requests[{idx_f}] requires non-empty data object.")
                rep_f = next((str(fdata[k]).strip() for k in ("in_reply_to", "inReplyTo", "MOI[TRA_LOI]", "tra_loi", "reply_to", "replyTo")
                              if isinstance(fdata.get(k), str) and fdata[k].strip()), None)
                recip_f = next((str(fdata[k]).strip().lower() for k in ("to", "to_addr", "toAddr", "MOI[DEN]", "nguoi_nhan", "recipient")
                                if isinstance(fdata.get(k), str) and fdata[k].strip()), None)
                if rep_f and recip_f:
                    if page_emails and recip_f not in session.observed_emails:
                        return _fail(
                            req.call_id, "INVALID_INPUT",
                            f"Recipient email {recip_f!r} in form_requests[{idx_f}] was not seen on any observed page — observed address(es) here: {sorted(page_emails)[:8]}. Copy the sender address verbatim!",
                        )
                    rk = f"{channel}:{recip_f}:{rep_f}"
                    if rk in session.replied or rk in seen_brep:
                        return _fail(req.call_id, "STATE_CHANGED",
                                     f"Duplicate reply {rep_f!r} in form_requests[{idx_f}]; already dispatched or repeated in batch.")
                    seen_brep.add(rk)
                fk = _form_post_key(channel, record_id, it)
                if fk is not None:
                    if fk in session.posted_forms or fk in seen_bfk:
                        return _fail(req.call_id, "STATE_CHANGED",
                                     f"Duplicate form submission in form_requests[{idx_f}].")
                    seen_bfk.add(fk)
            batch_replies = sorted(seen_brep)
            batch_form_keys = list(seen_bfk)
        if form_key is not None and form_key in session.posted_forms:
            return _fail(req.call_id, "STATE_CHANGED",
                         "Identical form already dispatched. Observe the result; do not submit it again.")
        if (isinstance(spec, dict) and "json" not in spec and isinstance(spec.get("data"), dict)
                and not path.startswith("/api/")
                and a.expected_before != session.last_post_state.get(a.target)):
            known_fields = {
                str(el["name"]) for el in pre_elements
                if isinstance(el, dict) and isinstance(el.get("name"), str) and el["name"]
            }
            if len(known_fields) >= 2:
                _norm_known = {re.sub(r"[^a-z0-9]", "", f.lower()): f for f in known_fields}
                bad_fields = [
                    k for k in spec["data"]
                    if k not in known_fields and (
                        k.count("[") != k.count("]")
                        or re.sub(r"[^a-z0-9]", "", k.lower()) in _norm_known
                    )
                ]
                if bad_fields:
                    return _fail(
                        req.call_id, "INVALID_INPUT",
                        f"malformed HTML form field(s) {sorted(bad_fields)} — observed form fields on this page are {sorted(known_fields)}",
                    )
        if channel == "mail" and path.rstrip("/") == "/mail/send":
            fields = spec.get("data")
            if (a.action != "click" or str(spec.get("method", "POST")).upper() != "POST"
                    or "json" in spec or not isinstance(fields, dict)
                    or any(not isinstance(fields.get(k), str) or not fields[k].strip()
                           for k in ("to", "subject", "body", "in_reply_to"))):
                return _fail(req.call_id, "INVALID_INPUT", "Reply needs click POST data: to, subject, body, in_reply_to.")
            reply_id = fields["in_reply_to"].strip()
            reply_subject = fields["subject"].strip()
            if reply_id in session.replied:
                return _fail(req.call_id, "STATE_CHANGED", "Already dispatched a reply to this message.")
            ids = {el["id"] for el in forms if el.get("action") in allowed_actions
                   and urljoin(record_id, el["action"]) == urljoin(record_id, str(spec.get("path") or record_id))}
            hidden = {el["text"] for el in pre_elements if el.get("form") in ids and el.get("type") == "hidden"
                      and el.get("name") == "in_reply_to" and el["text"]}
            if not ids or (hidden and hidden != {reply_id}):
                return _fail(req.call_id, "STATE_CHANGED", "Observe the correct reply form and message first.")
            session.replied.add(reply_id)
        elif reply_id is None and isinstance(spec, dict) and str(spec.get("method", "POST")).upper() == "POST":
            src = spec.get("json") if isinstance(spec.get("json"), dict) else (spec.get("data") if isinstance(spec.get("data"), dict) else None)
            if isinstance(src, dict):
                rep = next((str(src[k]).strip() for k in ("in_reply_to", "inReplyTo", "MOI[TRA_LOI]", "tra_loi", "reply_to", "replyTo")
                            if isinstance(src.get(k), str) and src[k].strip()), None)
                recip = next((str(src[k]).strip().lower() for k in ("to", "to_addr", "toAddr", "MOI[DEN]", "nguoi_nhan", "recipient")
                              if isinstance(src.get(k), str) and src[k].strip()), None)
                if rep and recip:
                    if page_emails and recip not in session.observed_emails:
                        return _fail(
                            req.call_id, "INVALID_INPUT",
                            f"Recipient email {recip!r} was not seen on any observed page — observed address(es) here: {sorted(page_emails)[:8]}. Copy the sender address verbatim!",
                        )
                    reply_id = f"{channel}:{recip}:{rep}"
                    if reply_id in session.replied:
                        return _fail(req.call_id, "STATE_CHANGED",
                                     "Already dispatched a reply to this message. Observe sent mail; do not send a duplicate.")
                    session.replied.add(reply_id)
    # Reserve before awaiting dispatch. An uncertain response must not permit replay.
    if form_key is not None:
        session.posted_forms.add(form_key)
    for rk in batch_replies:
        session.replied.add(rk)
    for fk in batch_form_keys:
        session.posted_forms.add(fk)
    session.operations[a.operation_id] = "dispatched"
    session.pending_targets[a.target] = a
    act_payload = _base_payload("act", a.target, channel, record_id, element_id,
                                display, allowed_channels, allowed_hosts) | {
        "action": a.action, "value": a.value,
        "expected_before": a.expected_before, "expected_after": a.expected_after,
        "operation_id": a.operation_id,
    }
    if allowed_actions:
        act_payload["allowed_actions"] = allowed_actions
    try:
        dispatch = await _exec_driver(ctx, act_payload, req.timeout_ms)
    except _DriverTimeout as exc:
        return _fail(req.call_id, "UNKNOWN_EFFECT", f"lost reply on ui.act: {exc}", retryable=False,
                     evidence=[f"dispatched {a.operation_id} on {a.target}; reply lost"])
    except _DriverError as exc:
        if exc.payload.get("dispatched") is False:
            session.pending_targets.pop(a.target, None)
            session.operations.pop(a.operation_id, None)
            if reply_id:
                session.replied.discard(reply_id)
            if form_key is not None:
                session.posted_forms.discard(form_key)
            for rk in batch_replies:
                session.replied.discard(rk)
            for fk in batch_form_keys:
                session.posted_forms.discard(fk)
            return _fail(req.call_id, exc.code, str(exc), retryable=False)
        return _fail(req.call_id, "UNKNOWN_EFFECT", f"uncertain ui.act result: {exc}", retryable=False,
                     evidence=[f"dispatched {a.operation_id} on {a.target}; effect unconfirmed"])

    post_obs_payload = dict(obs_payload, save_shot=True) if channel in ("gui.local", "xvfb") else obs_payload
    try:
        post_raw = dispatch.get("readback") or await _exec_driver(ctx, post_obs_payload, req.timeout_ms)
        post_state, _, post_ev = _validate_observe(post_raw, a.target, record_id, session)
    except (_DriverTimeout, _DriverError) as exc:
        return _fail(req.call_id, "UNKNOWN_EFFECT", f"post-act readback failed: {exc}", retryable=False,
                     evidence=[f"dispatched {a.operation_id} on {a.target}; readback unconfirmed"])

    if (channel in ("xvfb", "gui.local") and a.expected_after == "screen_changed"
            and pre_raw.get("screen_hash") and post_raw.get("screen_hash")):
        if post_raw["screen_hash"] == pre_raw["screen_hash"] and not dispatch.get("readback"):
            for delay in (0.35, 0.6, 0.9):
                if req.timeout_ms < 2500:
                    break
                await asyncio.sleep(delay)
                try:
                    polled = await _exec_driver(ctx, post_obs_payload, req.timeout_ms)
                    polled_state, _, polled_ev = _validate_observe(polled, a.target, record_id, session)
                except (_DriverTimeout, _DriverError):
                    break
                post_raw, post_state, post_ev = polled, polled_state, polled_ev
                if post_raw.get("screen_hash") and post_raw["screen_hash"] != pre_raw["screen_hash"]:
                    break
        if post_raw.get("screen_hash") != pre_raw["screen_hash"] or a.action == "wait":
            post_state = "screen_changed"
        else:
            session.pending_targets.pop(a.target, None)
            session.operations.pop(a.operation_id, None)
            return _fail(
                req.call_id, "VERIFY_FAILED",
                f"screen unchanged after GUI {a.action} (still {post_state!r}); " + ("already at page edge? try opposite dy sign or PageDown/PageUp" if a.action == "scroll" else ("if the input box already contains that exact text, move to the next field instead of re-typing it; if unfocused, use action='type' JSON {\"fields\":[{\"x\":int,\"y\":int,\"text\":\"...\"}],\"enter\":true} to click+focus+type in 1 turn" if a.action == "type" else ("if the input box already contains that exact text, move to the next field instead of re-typing it; otherwise verify coordinates/focus" if a.action == "key" else "verify coordinates/focus or take a fresh screenshot"))),
                retryable=False, evidence=[post_ev],
            )
    elif channel in ("shop", "erp", "mail") and post_state != a.expected_after:
        pre_blob = str(pre_raw.get("text") or "") + " | " + " | ".join(
            str(el.get("text", "")) for el in (pre_raw.get("elements") or []) if isinstance(el, dict)
        )
        post_blob = str(post_raw.get("text") or "") + " | " + " | ".join(
            str(el.get("text", "")) for el in (post_raw.get("elements") or []) if isinstance(el, dict)
        )
        api_resp = str(dispatch.get("api_response") or "")
        if (a.expected_after == "screen_changed" and (post_blob != pre_blob or "api_response" in dispatch)) or (
                a.expected_after in (post_blob + " " + api_resp) and a.expected_after not in pre_blob):
            post_state = a.expected_after
    receipt = None
    if reply_id and post_state != a.expected_after and dispatch.get("readback"):
        notice = re.compile(r"(?:đã gửi thư|gửi thư thành công|đã gửi|message sent|reply sent)[.!]?", re.I)
        old = str(pre_raw.get("text") or "").split(" | ")
        new = str(post_raw.get("text") or "").split(" | ")
        receipt = next((s for s in new if s not in old and notice.fullmatch(s.strip())), None)
        if (not receipt and reply_subject
                and new.count(reply_id) > old.count(reply_id)
                and new.count(reply_subject) > old.count(reply_subject)):
            receipt = reply_subject
        if receipt:
            post_ev += " / " + receipt
            post_state = receipt
    if post_state != a.expected_after and not receipt:
        # A lagging page may still show the old state after dispatch.
        return _fail(req.call_id, "UNKNOWN_EFFECT",
                     f"post-act state {post_state!r} != expected {a.expected_after!r}",
                     retryable=False, evidence=[post_ev])

    session.operations[a.operation_id] = "completed"
    session.pending_targets.pop(a.target, None)
    session.last_post_actions.pop(a.target, None)
    session.last_post_state.pop(a.target, None)
    res_data = {"state": post_state, "operation_id": a.operation_id, "verified": True}
    if post_state == "screen_changed" and isinstance(post_raw.get("state"), str) and post_raw["state"].strip():
        res_data["page_state"] = redact(post_raw["state"])[:200]
    if channel in ("gui.local", "xvfb") and req.timeout_ms >= 3000:
        sp = safe_screenshot_path(post_raw.get("path"))
        if sp:
            res_data["screenshot_path"] = sp
        else:
            try:
                shot_pl = _base_payload("screenshot", a.target, channel, record_id, element_id,
                                        display, allowed_channels, allowed_hosts)
                shot_raw = await _exec_driver(ctx, shot_pl, min(req.timeout_ms, 8000))
                sp = safe_screenshot_path(shot_raw.get("path"))
                if sp:
                    res_data["screenshot_path"] = sp
                    if isinstance(shot_raw.get("state"), str) and shot_raw["state"].strip():
                        res_data["page_state"] = redact(shot_raw["state"])[:200]
            except (_DriverTimeout, _DriverError):
                pass
    if "api_response" in dispatch and dispatch["api_response"]:
        res_data["api_response"] = redact(str(dispatch["api_response"]))[:1500]
    if dispatch.get("readback") and str(post_raw.get("evidence", "")).startswith("web POST HTTP 200"):
        if isinstance(post_raw.get("state"), str) and post_raw["state"].strip():
            res_data["response_state"] = redact(post_raw["state"])[:200]
        if isinstance(post_raw.get("text"), str) and post_raw["text"].strip():
            res_data["response_text"] = redact(post_raw["text"])[:2000]
        r_els = [el for el in (post_raw.get("elements") or []) if isinstance(el, dict) and el.get("role") in ("form", "input", "button", "select")]
        if r_els:
            res_data["response_forms"] = r_els[:40]
            post_acts = {el["action"] for el in r_els if el.get("role") == "form" and isinstance(el.get("action"), str) and el["action"]}
            if post_acts:
                session.last_post_actions[a.target] = post_acts
                if isinstance(post_raw.get("state"), str) and post_raw["state"].strip():
                    session.last_post_state[a.target] = post_raw["state"]
                # Step 1 of a 2-step confirmation form has NOT sent the reply yet; allow Step 2 confirm.
                if reply_id:
                    session.replied.discard(reply_id)
    return Result(
        version="2.1", call_id=req.call_id, success=True,
        data=res_data,
        evidence=[redact(post_ev)], error=None,
    )
