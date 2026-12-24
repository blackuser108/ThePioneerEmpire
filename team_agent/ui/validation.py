"""UI target parsing, path/secret guards, and fresh readback confirmation."""
import ipaddress
import posixpath
import re
from urllib.parse import urlparse

CHANNELS = frozenset({"web", "shop", "erp", "mail", "gui.local", "xvfb"})
_SECRET_PATH_RE = re.compile(r"(?:\.gui_token|\.session|api-keys\.json|/etc/shadow|\.ssh/)", re.I)
_SECRET_KV_RE = re.compile(r"(?i)(password|passwd|token|secret|cookie|authorization)\s*[:=]\s*\S+")


def parse_target(target: str) -> tuple[str, str, str, str | None]:
    """Return (channel, record_id, element_id, display) from target string."""
    raw = target.strip()
    channel = "web"
    rest = raw
    for prefix in CHANNELS:
        if raw.startswith(prefix + ":"):
            channel = prefix
            rest = raw[len(prefix) + 1 :]
            break
    display = None
    if channel == "xvfb":
        m = re.match(r"^(:?\d+):(.+)$", rest)
        if m:
            disp, rest = m.group(1), m.group(2)
            display = disp if disp.startswith(":") else f":{disp}"
        else:
            display = ":99"
    if "#" in rest:
        record_id, element_id = rest.split("#", 1)
    else:
        record_id, element_id = rest, ""
        if channel == "web" and ":" not in raw and "/" not in raw and raw != "current":
            element_id = raw
    return channel, record_id, element_id, display


def _is_local_host(host: str) -> bool:
    if host in {"localhost", "127.0.0.1", "0.0.0.0"}:
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private
    except ValueError:
        return "." not in host or host.endswith((".local", ".internal", ".test", ".localhost"))


def is_disallowed_target_or_value(text: str, allowed_hosts: set[str] | frozenset[str] | None = None) -> bool:
    """Reject secret paths and real external URLs (allow local/container hosts)."""
    if not text:
        return False
    if _SECRET_PATH_RE.search(text):
        return True
    for candidate in re.findall(r"https?://[^\s'\"#]+", text, flags=re.I):
        host = (urlparse(candidate).hostname or "").lower()
        if not host:
            return True
        if allowed_hosts is not None:
            if host not in allowed_hosts:
                return True
        elif not _is_local_host(host):
            return True
    return False


def safe_screenshot_path(path: object) -> str | None:
    """Normalize and restrict screenshot paths to /app/... or /tmp/... without traversal."""
    if not isinstance(path, str) or not path.startswith(("/app/", "/tmp/")):
        return None
    if ".." in path.split("/"):
        return None
    norm = posixpath.normpath(path)
    if not norm.startswith(("/app/", "/tmp/")):
        return None
    return norm


def redact(text: str) -> str:
    """Strip secret-like tokens or cookies before writing evidence or error messages."""
    cleaned = _SECRET_KV_RE.sub(r"\1=[REDACTED]", text)
    return _SECRET_PATH_RE.sub("[REDACTED_PATH]", cleaned)


def confirmed(action, observation, result) -> bool:
    """Require a fresh, non-stale observation of the same record in expected_after."""
    if not (
        result.success
        and any(e.strip() for e in result.evidence)
        and observation.target == action.target
        and action.expected_before != action.expected_after
        and (
            result.data.get("state") == action.expected_after
            or (action.expected_after == "screen_changed"
                and isinstance(result.data.get("state"), str)
                and bool(result.data.get("state"))
                and result.data.get("state") != action.expected_before)
        )
    ):
        return False
    if result.data.get("stale", False) or result.data.get("window_changed", False):
        return False
    rec = result.data.get("record_id")
    _, action_rec, _, _ = parse_target(action.target)
    if rec is not None and action_rec and action_rec != "current" and rec != action_rec:
        return False
    return True
