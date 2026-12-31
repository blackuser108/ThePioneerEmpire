"""Embedded container driver. Importing loads only a source constant."""

DRIVER_SOURCE = r'''
"""Repo-owned container UI driver for web (shop/ERP/mail), gui.local, and Xvfb."""
from html.parser import HTMLParser
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

_ALLOWED_GUI_ACTIONS = frozenset({"click", "double_click", "drag", "type", "key", "scroll", "wait"})


def _fail(code: str, message: str, *, dispatched: bool = False) -> dict:
    return {"error": {"code": code, "message": message}, "dispatched": dispatched}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _is_allowed_url(url: str, payload: dict) -> bool:
    ch = payload["channel"]
    allowed_hosts = payload.get("allowed_hosts")
    try:
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme != "http" or parsed.username is not None or parsed.fragment
                or any(ord(c) <= 32 for c in url) or "\\" in url):
            return False
        path = urllib.parse.unquote(parsed.path)
        if ("\\" in path or "%" in path or any(part.startswith(".") for part in path.split("/"))
                or any(ord(c) < 32 for c in path)):
            return False
        if allowed_hosts is not None and parsed.hostname not in allowed_hosts:
            return False
        # Offline fixtures opt in explicitly to a single loopback origin.
        if parsed.hostname == "127.0.0.1" and allowed_hosts == ["127.0.0.1"]:
            origin = (os.environ.get("TEAM_GUI_BASE_URL") if ch == "gui.local"
                      else json.loads(os.environ.get("TEAM_WEB_BASE_URLS", "{}")).get(ch))
            return origin == f"http://{parsed.netloc}"
        if ch == "gui.local":
            return parsed.netloc == "gui.local:8000"
        return ch in ("shop", "erp", "mail") and parsed.netloc == f"{ch}.local:8080"
    except ValueError:
        return False


def _png_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", data[16:24])
    return (w, h) if w > 0 and h > 0 else None


def _save_png(data: bytes, prefix: str) -> tuple[str, int, int] | None:
    dims = _png_size(data)
    if dims is None:
        return None
    tmp_dir = os.environ.get("TEAM_UI_TMP_DIR", "/tmp")
    if not tmp_dir.startswith(("/tmp", "/app")):
        return None
    os.makedirs(tmp_dir, exist_ok=True)
    path = f"{tmp_dir.rstrip('/')}/{prefix}_{uuid.uuid4().hex[:10]}.png"
    with open(path, "wb") as fh:
        fh.write(data)
    return path, dims[0], dims[1]


def _parse_xy(value: str) -> tuple[int, int] | None:
    raw = value.strip()
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if type(obj.get("x")) is int and type(obj.get("y")) is int:
                return obj["x"], obj["y"]
        except ValueError:
            return None
    m = re.match(r"^(-?\d+)\s*[,x ]\s*(-?\d+)$", raw)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _parse_drag(value: str) -> tuple[int, int, int, int] | None:
    raw = value.strip()
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            for keys in (("x", "y", "to_x", "to_y"), ("x1", "y1", "x2", "y2")):
                if all(type(obj.get(k)) is int for k in keys):
                    return tuple(obj[k] for k in keys)  # type: ignore[return-value]
        except ValueError:
            return None
    m = re.match(r"^(-?\d+)\s*,\s*(-?\d+)\s*(?:->|:|,|\s+)\s*(-?\d+)\s*,\s*(-?\d+)$", raw)
    return tuple(int(g) for g in m.groups()) if m else None


def _build_gui_action(action: str, value: str) -> dict | None:
    if action not in _ALLOWED_GUI_ACTIONS:
        return None
    raw = (value or "").strip()
    if action in ("click", "double_click"):
        xy = _parse_xy(raw)
        if not xy:
            return None
        gx = min(1279, max(0, xy[0])) if -8 <= xy[0] <= 1288 else xy[0]
        gy = min(719, max(0, xy[1])) if -8 <= xy[1] <= 728 else xy[1]
        out: dict = {"type": action, "x": gx, "y": gy}
        if action == "click" and raw.startswith("{"):
            try:
                obj = json.loads(raw)
                if obj.get("button") in ("left", "middle", "right"):
                    out["button"] = obj["button"]
            except ValueError:
                pass
        return out
    if action == "drag":
        coords = _parse_drag(raw)
        if not coords:
            return None
        return {"type": "drag", "x": coords[0], "y": coords[1], "to_x": coords[2], "to_y": coords[3]}
    if action == "type":
        text = value
        if raw.startswith("{"):
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict) and isinstance(obj.get("text"), str):
                    text = obj["text"]
            except ValueError:
                pass
        return {"type": "type", "text": text} if text else None
    if action == "key":
        if not raw:
            return None
        keys = None
        if raw.startswith(("[", "{")):
            try:
                obj = json.loads(raw)
                if isinstance(obj, list) and all(isinstance(k, str) and k.strip() for k in obj):
                    keys = [k.strip().lower() for k in obj]
                elif isinstance(obj, dict) and isinstance(obj.get("keys"), list):
                    keys = [str(k).strip().lower() for k in obj["keys"] if str(k).strip()]
                elif isinstance(obj, dict) and isinstance(obj.get("key"), str):
                    keys = [p.strip().lower() for p in re.split(r"[+\s]+", obj["key"].strip()) if p.strip()]
            except ValueError:
                pass
        if not keys:
            keys = [p.strip().lower() for p in re.split(r"[+\s]+", raw) if p.strip()]
        _kmap = {"minus": "-", "dash": "-", "plus": "=", "equal": "=", "equals": "=", "slash": "/"}
        keys = [_kmap.get(k, k) for k in keys]
        return {"type": "key", "keys": keys} if keys else None
    if action == "scroll":
        x, y, dy = 640, 360, 3
        if raw.startswith("{"):
            try:
                obj = json.loads(raw)
                x = int(obj.get("x", 640))
                y = int(obj.get("y", 360))
                if "dy" in obj:
                    dy = int(obj["dy"])
                else:
                    amt = int(obj.get("amount", obj.get("delta", 3)))
                    dy = -abs(amt) if str(obj.get("direction", "down")).lower() == "up" else abs(amt)
            except (ValueError, TypeError):
                return None
        else:
            m3 = re.match(r"^(\d+)\s*,\s*(\d+)\s*,\s*(-?\d+)$", raw)
            if m3:
                x, y, dy = int(m3.group(1)), int(m3.group(2)), int(m3.group(3))
            else:
                nums = re.findall(r"\d+", raw)
                amt = int(nums[0]) if nums else 3
                dy = -amt if (raw.startswith("-") or raw.lower().startswith("up")) else amt
        if dy == 0:
            dy = 3
        dy = max(-10, min(10, dy))
        return {"type": "scroll", "x": x, "y": y, "dy": dy}
    # wait: env_api expects seconds in (0, 10]
    sec = 1.0
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if "seconds" in obj:
                sec = float(obj["seconds"])
            elif "ms" in obj:
                sec = float(obj["ms"]) / 1000.0
        except (ValueError, TypeError):
            pass
    elif raw:
        try:
            v = float(raw)
            sec = v / 1000.0 if v > 10 else v
        except ValueError:
            pass
    return {"type": "wait", "seconds": max(0.1, min(sec, 10.0))}


class _DomParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.elements = []
        self.scripts = []
        self.texts = []
        self.body_chunks = []
        self._body_len = 0
        self.state = None
        self.title = ""
        self._in_title = False
        self._skip = 0
        self._cur = None
        self._cur_text = []
        self._form = None

    def handle_starttag(self, tag, attrs):
        ad = dict(attrs)
        if tag == "script" and ad.get("src"):
            self.scripts.append(str(ad["src"]))
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if self.state is None and ad.get("data-state"):
            self.state = ad["data-state"]
        role = ad.get("role") or {"a": "link", "button": "button", "input": "input",
                                  "select": "select", "textarea": "input", "form": "form"}.get(tag)
        if role:
            eid = ad.get("id") or ad.get("name") or ad.get("data-id") or f"{role}-{len(self.elements)+1}"
            el = {"id": str(eid), "role": str(role), "text": str(ad.get("value") or ad.get("aria-label") or "")}
            if ad.get("href"):
                el["href"] = str(ad["href"])
            if ad.get("action"):
                el["action"] = str(ad["action"])
            if ad.get("method"):
                el["method"] = str(ad["method"]).upper()
            if "disabled" in ad:
                el["enabled"] = False
            if tag == "form":
                self._form = el["id"]
            elif self._form and tag in ("input", "textarea", "button", "select"):
                el["form"] = self._form
                if ad.get("name"):
                    el["name"] = ad["name"]
                if tag == "input":
                    el["type"] = ad.get("type", "text").lower()
                    if el["type"] == "password" or re.search(r"token|session|secret|passw|csrf", el.get("name", eid), re.I):
                        el["text"] = "[redacted]"
            if tag in ("input", "form"):
                self.elements.append(el)
            else:
                self._cur = el
                self._cur_text = []

    def handle_data(self, data):
        if self._skip > 0:
            return
        s = data.strip()
        if not s:
            return
        if self._in_title:
            self.title += (" " if self.title else "") + s
        if self._body_len < 12000:
            self.body_chunks.append(s)
            self._body_len += len(s) + 1
        if self._cur is not None:
            self._cur_text.append(s)
        elif len(self.texts) < 20:
            self.texts.append(s)

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        if tag in ("script", "style", "noscript") and self._skip > 0:
            self._skip -= 1
        if tag == "title":
            self._in_title = False
        if self._cur is not None and tag in ("a", "button", "select", "textarea"):
            if self._cur_text:
                self._cur["text"] = " ".join(self._cur_text)
            self.elements.append(self._cur)
            self._cur = None
            self._cur_text = []


def _http_req(url: str, *, method: str = "GET", headers: dict | None = None,
              body: bytes | None = None, timeout: float = 10.0) -> tuple[int, str, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as exc:
        with exc:
            if (exc.code in (301, 302, 303, 307, 308) and method == "POST") or (exc.code in (301, 302, 303, 307, 308) and method == "GET"):
                return exc.code, exc.headers.get("Location", ""), b""
            try:
                err_body = exc.read(8192)
            except OSError:
                err_body = b""
            return exc.code, "", err_body


def _web_url(payload: dict) -> str:
    rec = payload.get("record_id", "")
    if rec.startswith(("http://", "https://")):
        raw_url = rec
    else:
        env_urls = os.environ.get("TEAM_WEB_BASE_URLS")
        bases = json.loads(env_urls) if env_urls else {}
        ch = payload["channel"]
        base = bases.get(ch) or (f"http://{ch}.local:8080" if ch in ("shop", "erp", "mail") else "http://localhost:8080")
        path = "/" if rec in ("", "current") else (rec if rec.startswith("/") else f"/{rec}")
        raw_url = f"{base.rstrip('/')}{path}"
    if any(ord(c) < 32 for c in raw_url):
        return raw_url
    parsed = urllib.parse.urlsplit(raw_url)
    if parsed.query and any(ord(c) > 127 or c == " " for c in parsed.query):
        enc_q = urllib.parse.quote(parsed.query, safe="=&+%-._~:/")
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, enc_q, parsed.fragment))
    return raw_url


def _handle_web(payload: dict, timeout: float) -> dict:
    op = payload["op"]
    if op == "screenshot":
        if not any(shutil.which(b) for b in ("chromium", "chromium-browser", "google-chrome")):
            return _fail("UNAVAILABLE", "web screenshot requires chromium/playwright; use ui.observe")
        return _fail("UNAVAILABLE", "headless web screenshot driver not configured")

    url = _web_url(payload)
    if not _is_allowed_url(url, payload):
        return _fail("INVALID_INPUT", "disallowed web target host")

    sess_file = os.environ.get("TEAM_SESSION_FILE", "/app/.session")
    headers = {}
    if os.path.isfile(sess_file):
        with open(sess_file, encoding="utf-8") as fh:
            cookie = fh.read().strip()
        if cookie:
            headers["Cookie"] = cookie

    if op == "observe":
        obs_url = url
        try:
            for _ in range(3):
                status, ctype, raw = _http_req(obs_url, headers=headers, timeout=timeout)
                if status in (301, 302, 303, 307) and ctype:
                    nxt = urllib.parse.urljoin(obs_url, ctype)
                    if _is_allowed_url(nxt, payload) and urllib.parse.urlsplit(nxt).netloc == urllib.parse.urlsplit(obs_url).netloc:
                        obs_url = nxt
                        continue
                break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return _fail("UNAVAILABLE", f"web observe failed: {type(exc).__name__}")
        if status in (401, 403):
            return _fail("UNAVAILABLE", f"web auth rejected (HTTP {status})")
        if status >= 300:
            return _fail("UNAVAILABLE", f"web HTTP {status}")
        ct_low = ctype.lower()
        bin_ext = None
        if raw.startswith(b"%PDF-") or "application/pdf" in ct_low:
            bin_ext = ".pdf"
        elif raw.startswith(b"\x89PNG\r\n\x1a\n") or "image/png" in ct_low:
            bin_ext = ".png"
        elif raw.startswith(b"\xff\xd8\xff") or "image/jpeg" in ct_low:
            bin_ext = ".jpg"
        if bin_ext and len(raw) <= 20 * 1024 * 1024:
            tmp_dir = os.environ.get("TEAM_UI_TMP_DIR", "/tmp")
            if tmp_dir.startswith(("/tmp", "/app")):
                os.makedirs(tmp_dir, exist_ok=True)
                sha = hashlib.sha256(raw).hexdigest()[:12]
                saved_path = f"{tmp_dir.rstrip('/')}/web_att_{sha}{bin_ext}"
                with open(saved_path, "wb") as fh:
                    fh.write(raw)
                return {
                    "state": f"attachment:{saved_path}",
                    "elements": [],
                    "text": f"Saved binary attachment to {saved_path} ({len(raw)} bytes). Call doc_extract(path={saved_path!r}, fields=['text']) to read it.",
                    "record_id": payload["record_id"],
                    "evidence": f"web attachment saved to {saved_path}",
                }
        text = raw.decode("utf-8", errors="replace")
        if "json" in ct_low or text.lstrip().startswith(("{", "[")):
            try:
                doc = json.loads(text)
                if isinstance(doc, dict) and isinstance(doc.get("state"), str):
                    return {
                        "state": doc["state"],
                        "elements": doc.get("elements") if isinstance(doc.get("elements"), list) else [],
                        "text": json.dumps(doc, ensure_ascii=False)[:12000],
                        "record_id": str(doc.get("record_id", payload["record_id"])),
                        "evidence": f"web json observe HTTP {status}",
                    }
                if isinstance(doc, (dict, list)):
                    return {
                        "state": f"json:{payload['record_id'] or '/'}",
                        "elements": [],
                        "text": json.dumps(doc, ensure_ascii=False)[:12000],
                        "record_id": payload["record_id"],
                        "evidence": f"web json observe HTTP {status}",
                    }
            except ValueError:
                pass
        def _js_api_summary(js_src: str) -> str:
            lines = js_src.splitlines()
            api_paths = sorted(set(re.findall(r"(/api/[A-Za-z0-9_./{}$-]+)", js_src)))
            mut_snippets, get_snippets = [], []
            seen_mut, seen_get = set(), set()
            for idx, ln in enumerate(lines):
                if re.search(r'(method\s*:\s*[\x22\x27](?:POST|PUT|PATCH|DELETE)|\bPOST\b|\bPUT\b|\bPATCH\b|\bDELETE\b|JSON\.stringify|api\([^;]{0,180}/api/[^;]{0,180},)', ln):
                    for j in range(max(0, idx - 3), min(len(lines), idx + 2)):
                        if j not in seen_mut:
                            s = lines[j].strip()
                            if not s:
                                continue
                            if j != idx and s.startswith(("fields([", "back(", "heading(", "return frame(", "if (ME.", "const cols", "const supplier")):
                                continue
                            seen_mut.add(j)
                            mut_snippets.append(f"{j+1}: {s[:180]}")
            for idx, ln in enumerate(lines):
                if "/api/" in ln and idx not in seen_mut:
                    if idx not in seen_get:
                        seen_get.add(idx)
                        get_snippets.append(f"{idx+1}: {lines[idx][:160]}")
            parts = ["API_PATHS: " + json.dumps(api_paths, ensure_ascii=False)]
            if mut_snippets:
                parts.append("MUTATIONS (POST/PUT/PATCH/DELETE):\n" + "\n".join(mut_snippets[:320]))
            summary = "\n".join(parts)
            if len(summary) < 12000 and get_snippets:
                summary += "\nOTHER_API_LINES:\n" + "\n".join(get_snippets[:40])
            return summary

        if "javascript" in ctype.lower() or obs_url.lower().endswith(".js"):
            summary = _js_api_summary(text)
            if len(text) <= 9000:
                out_text = summary + "\n--- FULL SCRIPT ---\n" + text
            else:
                out_text = summary[:13800]
            return {
                "state": f"script:{payload['record_id']}",
                "elements": [],
                "text": out_text[:13800],
                "record_id": payload["record_id"],
                "evidence": f"web script observe HTTP {status} ({len(text)} bytes)",
            }
        parser = _DomParser()
        parser.feed(text)
        state = parser.state or parser.title or (" | ".join(parser.texts[:3]) or f"http:{status}")
        els = parser.elements[:180]
        body_text = " | ".join(parser.body_chunks)[:8000]
        if not els and parser.scripts:
            els = [{"id": f"script-{i+1}", "role": "link", "text": f"SPA script: {src}", "href": src}
                   for i, src in enumerate(parser.scripts[:10])]
            for src in parser.scripts[:2]:
                if isinstance(src, str) and src.startswith("/") and not src.startswith("//"):
                    js_url = urllib.parse.urljoin(obs_url, src)
                    if _is_allowed_url(js_url, payload) and urllib.parse.urlsplit(js_url).netloc == urllib.parse.urlsplit(obs_url).netloc:
                        try:
                            js_st, _, js_raw = _http_req(js_url, headers=headers, timeout=min(timeout, 5.0))
                            if js_st == 200 and js_raw:
                                js_sum = _js_api_summary(js_raw.decode("utf-8", errors="replace"))
                                if js_sum:
                                    body_text = (body_text + f"\n[{src}]\n" + js_sum)[:13800]
                                    break
                        except (urllib.error.URLError, TimeoutError, OSError):
                            pass
        return {
            "state": state[:200],
            "elements": els,
            "text": body_text,
            "record_id": payload["record_id"],
            "evidence": f"web html observe HTTP {status}",
        }

    # act on web via HTTP form/JSON POST (never retries)
    if payload.get("action") in ("wait", "scroll"):
        return _fail("INVALID_INPUT", "Read links using ui.observe. Wait and scroll do not submit forms.")
    val = payload.get("value", "")
    if isinstance(val, str) and val.lstrip().startswith("{"):
        try:
            _vobj = json.loads(val)
        except ValueError:
            _vobj = None
        if isinstance(_vobj, dict) and (set(_vobj) & {"clicks", "fields"}) and not (set(_vobj) & {"path", "requests"}):
            return _fail("INVALID_INPUT", 'Pixel clicks/fields macros are ONLY for gui.local/xvfb! On web HTTP channels (shop/erp/mail), pass JSON {"path":"/endpoint","method":"POST","data":{...}} or {"path":"/api/...","method":"POST","json":{...}}.')
    method, post_url, body_bytes = "POST", url, None
    post_headers = dict(headers)
    if val.strip().startswith("{"):
        try:
            spec = json.loads(val)
        except ValueError:
            return _fail("INVALID_INPUT", "invalid web act JSON value")
        if isinstance(spec, dict) and isinstance(spec.get("requests"), list):
            reqs = spec["requests"]
            if not reqs or len(reqs) > 60:
                return _fail("INVALID_INPUT", "web batch requests must contain 1..60 entries")
            base_netloc = urllib.parse.urlsplit(url).netloc
            prepared = []
            for idx_r, item in enumerate(reqs):
                if not isinstance(item, dict):
                    return _fail("INVALID_INPUT", f"web batch item {idx_r} must be an object")
                m = str(item.get("method", "POST")).upper()
                if m not in ("POST", "PUT", "PATCH"):
                    return _fail("INVALID_INPUT", f"disallowed web batch method {m} at item {idx_r}")
                rp = str(item.get("path") or "").strip()
                if not rp or any(part.startswith(".") for part in urllib.parse.unquote(urllib.parse.urlsplit(rp).path).split("/")):
                    return _fail("INVALID_INPUT", f"disallowed web batch path at item {idx_r}")
                item_url = rp if rp.startswith(("http://", "https://")) else urllib.parse.urljoin(url, rp)
                item_parts = urllib.parse.urlsplit(item_url)
                if (item_parts.netloc != base_netloc
                        or not item_parts.path.startswith("/api/")
                        or item_parts.path.rstrip("/") == "/mail/send"
                        or not _is_allowed_url(item_url, payload)):
                    return _fail("INVALID_INPUT", f"web batch item {idx_r} must target same-host /api/ endpoint")
                ihdr = dict(headers)
                ibody = None
                if "json" in item:
                    ibody = json.dumps(item["json"]).encode("utf-8")
                    ihdr["Content-Type"] = "application/json"
                elif "data" in item:
                    ibody = urllib.parse.urlencode(item["data"]).encode("utf-8")
                    ihdr["Content-Type"] = "application/x-www-form-urlencoded"
                else:
                    extra_i = {k: v for k, v in item.items() if k not in ("path", "method")}
                    if extra_i:
                        ibody = json.dumps(extra_i).encode("utf-8")
                        ihdr["Content-Type"] = "application/json"
                prepared.append((m, item_url, ihdr, ibody, item_parts.path))
            results = []
            for idx_r, (m, item_url, ihdr, ibody, rel_path) in enumerate(prepared):
                try:
                    st_i, _, rb_i = _http_req(item_url, method=m, headers=ihdr, body=ibody, timeout=timeout)
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    return _fail("UNKNOWN_EFFECT", f"web batch transport error at item {idx_r} ({idx_r}/{len(prepared)} applied): {type(exc).__name__}", dispatched=True)
                if 300 <= st_i < 400 or st_i >= 500:
                    return _fail("UNKNOWN_EFFECT", f"web batch HTTP {st_i} at item {idx_r} ({idx_r}/{len(prepared)} applied)", dispatched=True)
                if st_i in (409, 412):
                    if idx_r == 0:
                        return _fail("STATE_CHANGED", f"web batch conflict HTTP {st_i} at item 0", dispatched=False)
                    return _fail("UNKNOWN_EFFECT", f"web batch conflict HTTP {st_i} at item {idx_r} ({idx_r}/{len(prepared)} applied)", dispatched=True)
                if st_i >= 400:
                    detail_i = " ".join(re.sub(r"<[^>]+>", " ", rb_i.decode("utf-8", errors="replace")).split())[:200]
                    if idx_r == 0:
                        return _fail("VERIFY_FAILED", f"web batch rejected HTTP {st_i} at item 0: {detail_i}", dispatched=False)
                    return _fail("UNKNOWN_EFFECT", f"web batch rejected HTTP {st_i} at item {idx_r} ({idx_r}/{len(prepared)} applied): {detail_i}", dispatched=True)
                results.append({"i": idx_r, "path": rel_path, "status": st_i, "body": rb_i.decode("utf-8", errors="replace")[:100]})
            return {
                "ok": True,
                "evidence": f"web batch {len(results)} API requests OK",
                "api_response": json.dumps({"completed": len(results), "results": results}, ensure_ascii=False)[:1900],
            }
        if isinstance(spec, dict) and isinstance(spec.get("form_requests"), list):
            freqs = spec["form_requests"]
            if not freqs or len(freqs) > 60:
                return _fail("INVALID_INPUT", "web form_requests must contain 1..60 entries")
            base_netloc = urllib.parse.urlsplit(url).netloc
            prepared_f = []
            for idx_r, item in enumerate(freqs):
                if not isinstance(item, dict):
                    return _fail("INVALID_INPUT", f"form_requests[{idx_r}] must be an object")
                m = str(item.get("method", "POST")).upper()
                if m != "POST":
                    return _fail("INVALID_INPUT", f"form_requests[{idx_r}] only supports POST")
                rp = str(item.get("path") or "").strip()
                if not rp or any(part.startswith(".") for part in urllib.parse.unquote(urllib.parse.urlsplit(rp).path).split("/")):
                    return _fail("INVALID_INPUT", f"disallowed form_requests path at item {idx_r}")
                item_url = rp if rp.startswith(("http://", "https://")) else urllib.parse.urljoin(url, rp)
                item_parts = urllib.parse.urlsplit(item_url)
                if (item_parts.netloc != base_netloc
                        or item_parts.path.rstrip("/") == "/mail/send"
                        or not _is_allowed_url(item_url, payload)):
                    return _fail("INVALID_INPUT", f"form_requests[{idx_r}] must target same-host non-/mail/send form")
                fdata = item.get("data")
                if not isinstance(fdata, dict) or not fdata:
                    return _fail("INVALID_INPUT", f"form_requests[{idx_r}] requires non-empty data object")
                ihdr = dict(headers)
                ihdr["Content-Type"] = "application/x-www-form-urlencoded"
                ibody = urllib.parse.urlencode(fdata).encode("utf-8")
                prepared_f.append((item_url, ihdr, ibody, item_parts.path, fdata))
            fresults = []
            for idx_r, (item_url, ihdr, ibody, rel_path, fdata_i) in enumerate(prepared_f):
                try:
                    st_i, loc_i, rb_i = _http_req(item_url, method="POST", headers=ihdr, body=ibody, timeout=timeout)
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    return _fail("UNKNOWN_EFFECT", f"form_requests transport error at item {idx_r} ({idx_r}/{len(prepared_f)} applied): {type(exc).__name__}", dispatched=(idx_r > 0))
                if st_i in (301, 302, 303, 307, 308):
                    loc = loc_i.strip() if isinstance(loc_i, str) else ""
                    if loc:
                        loc_url = urllib.parse.urljoin(item_url, loc)
                        if urllib.parse.urlsplit(loc_url).netloc != base_netloc:
                            return _fail("UNKNOWN_EFFECT", f"form_requests unsafe redirect at item {idx_r}", dispatched=True)
                elif st_i >= 500:
                    return _fail("UNKNOWN_EFFECT", f"form_requests HTTP {st_i} at item {idx_r} ({idx_r}/{len(prepared_f)} applied)", dispatched=(idx_r > 0))
                elif st_i >= 400:
                    detail_i = " ".join(re.sub(r"<[^>]+>", " ", rb_i.decode("utf-8", errors="replace")).split())[:200]
                    if idx_r == 0:
                        return _fail("VERIFY_FAILED", f"form_requests rejected HTTP {st_i} at item 0: {detail_i}", dispatched=False)
                    return _fail("UNKNOWN_EFFECT", f"form_requests rejected HTTP {st_i} at item {idx_r} ({idx_r}/{len(prepared_f)} applied): {detail_i}", dispatched=True)
                item_res = {"i": idx_r, "path": rel_path, "status": st_i}
                if st_i == 200 and rb_i and b"<" in rb_i[:200]:
                    p2 = _DomParser()
                    p2.feed(rb_i.decode("utf-8", errors="replace"))
                    st2 = (p2.state or p2.title or "")[:120]
                    if st2:
                        item_res["state"] = st2
                    confirm_fields = None
                    for el in p2.elements:
                        if el.get("role") == "form" and str(el.get("method", "GET")).upper() == "POST":
                            f_act = urllib.parse.urlsplit(urllib.parse.urljoin(item_url, str(el.get("action") or rel_path))).path
                            if f_act.rstrip("/") == rel_path.rstrip("/"):
                                f_inputs = {
                                    inp["name"]: str(inp.get("text", ""))
                                    for inp in p2.elements
                                    if inp.get("form") == el["id"] and isinstance(inp.get("name"), str) and inp["name"]
                                }
                                if f_inputs and (set(f_inputs) - set(fdata_i)):
                                    confirm_fields = f_inputs
                                    break
                    if confirm_fields is not None:
                        cjson = json.dumps(confirm_fields, ensure_ascii=False)[:300]
                        if idx_r == 0:
                            return _fail(
                                "VERIFY_FAILED",
                                f"form_requests[0] returned a 2-step confirmation page ({st2!r}) without committing — include all confirmation fields {cjson} in each item's data and retry",
                                dispatched=False,
                            )
                        return _fail(
                            "UNKNOWN_EFFECT",
                            f"form_requests[{idx_r}] returned a 2-step confirmation page ({st2!r}) after {idx_r}/{len(prepared_f)} applied — include {cjson}",
                            dispatched=True,
                        )
                fresults.append(item_res)
            return {
                "ok": True,
                "evidence": f"web form batch {len(fresults)}/{len(prepared_f)} applied",
                "api_response": json.dumps({"completed": len(fresults), "results": fresults[:20]}, ensure_ascii=False)[:1900],
            }
        method = str(spec.get("method", "POST")).upper()
        if method not in ("POST", "PUT", "PATCH"):
            return _fail("INVALID_INPUT", f"disallowed web act method {method}; for GET forms/links use ui_observe with query params instead of ui_act")
        if spec.get("path"):
            p = str(spec["path"])
            if any(part.startswith(".") for part in urllib.parse.unquote(urllib.parse.urlsplit(p).path).split("/")):
                return _fail("INVALID_INPUT", "disallowed web act path")
            post_url = p if p.startswith(("http://", "https://")) else urllib.parse.urljoin(url, p)
        # Only the pre-observed record has a matching post-action readback.
        # A different form endpoint needs its own observation, even on this host.
        allowed_actions = {urllib.parse.urljoin(url, a) for a in (payload.get("allowed_actions") or []) if isinstance(a, str)}
        same_host_api = (
            urllib.parse.urlsplit(post_url).netloc == urllib.parse.urlsplit(url).netloc
            and urllib.parse.urlsplit(post_url).path.startswith("/api/")
            and ("json" in spec or urllib.parse.urlsplit(url).path.startswith("/api/"))
        )
        if (post_url != url and post_url not in allowed_actions and not same_host_api) or not _is_allowed_url(post_url, payload):
            return _fail(
                "INVALID_INPUT",
                "web act must target the observed record: for HTML forms (non-/api/), do NOT reuse a list page or different record and do NOT observe the POST action URL — "
                "first ui_observe the exact detail page containing that form action (if that detail page was already observed and no longer contains the form, the record is already in a final state).",
            )
        if "json" in spec:
            if not isinstance(spec["json"], dict):
                return _fail("INVALID_INPUT", 'web API json body must be a JSON object {...}, not a list — to send multiple items use {"requests":[{"path":"/api/...","method":"POST","json":{...}},...]}')
            body_bytes = json.dumps(spec["json"]).encode("utf-8")
            post_headers["Content-Type"] = "application/json"
        elif "data" in spec:
            body_bytes = urllib.parse.urlencode(spec["data"]).encode("utf-8")
            post_headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            extra = {k: v for k, v in spec.items() if k not in ("path", "method")}
            if extra:
                if urllib.parse.urlsplit(post_url).path.startswith("/api/"):
                    body_bytes = json.dumps(extra).encode("utf-8")
                    post_headers["Content-Type"] = "application/json"
                else:
                    body_bytes = urllib.parse.urlencode(extra).encode("utf-8")
                    post_headers["Content-Type"] = "application/x-www-form-urlencoded"
    else:
        body_bytes = urllib.parse.urlencode({"action": payload["action"], "value": val,
                                             "operation_id": payload["operation_id"]}).encode("utf-8")
        post_headers["Content-Type"] = "application/x-www-form-urlencoded"

    try:
        status, location, resp_body = _http_req(post_url, method=method, headers=post_headers, body=body_bytes, timeout=timeout)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return _fail("UNKNOWN_EFFECT", f"web act transport error: {type(exc).__name__}", dispatched=True)
    if status == 303 and method == "POST" and location:
        # A POST is never repeated. Only GET the original path, possibly with
        # a confirmation query, or the inbox after replying to a message.
        try:
            redirect = urllib.parse.urljoin(post_url, location)
            parts, before, post_parts = (
                urllib.parse.urlsplit(redirect),
                urllib.parse.urlsplit(url),
                urllib.parse.urlsplit(post_url),
            )
            same = parts.path == before.path
            inbox = payload["channel"] == "mail" and (parts.path == "/mail" or (parts.path == post_parts.path and parts.path != "/mail/send" and bool(parts.query)))
            same_host_app = (
                payload["channel"] in ("shop", "erp", "web")
                and (parts.path != post_parts.path or parts.path == before.path)
            )
            if (_is_allowed_url(redirect, payload) and parts.netloc == before.netloc
                    and (same or inbox or same_host_app)
                    and not re.search(r"token|session|secret|passw|csrf", parts.query, re.I)):
                readback = _handle_web(dict(payload, op="observe", record_id=redirect), timeout)
                if not readback.get("error") and readback.get("record_id") == redirect:
                    readback["record_id"] = payload["record_id"]
                    readback["evidence"] = "POST HTTP 303 followed by independent GET: " + readback["evidence"]
                    return {"ok": True, "readback": readback}
        except (OSError, ValueError, urllib.error.URLError):
            pass
        return _fail("UNKNOWN_EFFECT", "web POST HTTP 303 has no safe readback", dispatched=True)
    if 300 <= status < 400 or status >= 500:
        return _fail("UNKNOWN_EFFECT", f"web act HTTP {status}", dispatched=True)
    if status in (409, 412):
        return _fail("STATE_CHANGED", f"web act conflict HTTP {status}", dispatched=False)
    if status >= 400:
        raw_err = resp_body.decode("utf-8", errors="replace")
        raw_err = re.sub(r"<(head|nav|style|script)[^>]*>.*?</\1>", " ", raw_err, flags=re.I | re.S)
        detail = re.sub(r"<[^>]+>", " ", raw_err)
        detail = " ".join(detail.split())[:500]
        msg = f"web act rejected HTTP {status}: {detail}" if detail else f"web act rejected HTTP {status}"
        return _fail("VERIFY_FAILED", msg, dispatched=False)
    out = {"ok": True, "evidence": f"web {method} HTTP {status}"}
    if urllib.parse.urlsplit(post_url).path.startswith("/api/") and 200 <= status < 300:
        out["api_response"] = resp_body.decode("utf-8", errors="replace")[:2000]
    elif method == "POST" and status == 200 and resp_body and b"<" in resp_body[:200]:
        text2 = resp_body.decode("utf-8", errors="replace")
        p2 = _DomParser()
        p2.feed(text2)
        st2 = p2.state or p2.title or (" | ".join(p2.texts[:3]) or f"http:{status}")
        out["readback"] = {
            "state": st2[:200],
            "elements": p2.elements[:180],
            "text": " | ".join(p2.body_chunks)[:8000],
            "record_id": payload["record_id"],
            "evidence": f"web POST HTTP 200 html response",
        }
    return out


def _handle_gui_local(payload: dict, timeout: float) -> dict:
    base = os.environ.get("TEAM_GUI_BASE_URL", "http://gui.local:8000").rstrip("/")
    if not _is_allowed_url(base, payload):
        return _fail("INVALID_INPUT", "disallowed gui.local base URL")
    tok_file = os.environ.get("TEAM_GUI_TOKEN_FILE", "/app/.gui_token")
    if not os.path.isfile(tok_file):
        return _fail("UNAVAILABLE", "missing /app/.gui_token")
    with open(tok_file, encoding="utf-8") as fh:
        token = fh.read().strip()
    if not token:
        return _fail("UNAVAILABLE", "empty gui token")
    auth = {"Authorization": f"Bearer {token}"}

    op = payload["op"]
    if op in ("observe", "screenshot"):
        try:
            status, _, raw = _http_req(f"{base}/v1/screenshot", headers=auth, timeout=timeout)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return _fail("UNAVAILABLE", f"gui.local screenshot failed: {type(exc).__name__}")
        if status != 200:
            return _fail("UNAVAILABLE", f"gui.local screenshot HTTP {status}")
        dims = _png_size(raw)
        if not dims:
            return _fail("VERIFY_FAILED", "gui.local returned invalid PNG")
        sha = hashlib.sha256(raw).hexdigest()[:12]
        if op == "screenshot":
            saved = _save_png(raw, "ui_gui")
            if not saved:
                return _fail("VERIFY_FAILED", "cannot save gui.local screenshot")
            path, w, h = saved
            return {"path": path, "width": w, "height": h, "screen_hash": sha,
                    "state": f"gui.local|screen:{sha}",
                    "evidence": f"gui.local screenshot {w}x{h} sha={sha}"}
        out = {
            "state": f"gui.local|screen:{sha}",
            "screen_hash": sha,
            "elements": [{"id": "desktop", "role": "window", "text": f"gui.local {dims[0]}x{dims[1]}"}],
            "record_id": payload["record_id"],
            "evidence": f"gui.local screen {dims[0]}x{dims[1]} sha={sha}",
        }
        if payload.get("save_shot"):
            saved = _save_png(raw, "ui_gui")
            if saved:
                out["path"] = saved[0]
        return out

    if payload["action"] in ("type", "key") and "gui.local:8000" in str(payload.get("value") or "").lower():
        return _fail("INVALID_INPUT", "gui.local:8000 is the screenshot/action API, NOT the web app URL — never type gui.local:8000 into Chromium!")
    seq_bodies = None
    if payload["action"] == "type" and (payload.get("value") or "").strip().startswith("{"):
        try:
            obj = json.loads(payload["value"])
        except ValueError:
            obj = None
        if isinstance(obj, dict) and (isinstance(obj.get("fields"), list) or ("x" in obj and "y" in obj and isinstance(obj.get("text"), str))):
            items = obj["fields"] if isinstance(obj.get("fields"), list) else [obj]
            if not items or len(items) > 12:
                return _fail("INVALID_INPUT", "gui.local form fields must contain 1..12 entries")
            if len(items) >= 3 and (obj.get("submit") is not None or obj.get("enter")):
                return _fail("INVALID_INPUT", "For gui.local forms with >=3 fields, omit submit/enter first so you can visually verify every field on the screenshot before clicking Send/Submit in a separate call.")
            steps = []
            for it in items:
                if not isinstance(it, dict) or type(it.get("x")) is not int or type(it.get("y")) is not int or not isinstance(it.get("text"), str):
                    return _fail("INVALID_INPUT", "each gui.local form field needs integer x, y and string text")
                gx = min(1279, max(0, it["x"])) if -8 <= it["x"] <= 1288 else it["x"]
                gy = min(719, max(0, it["y"])) if -8 <= it["y"] <= 728 else it["y"]
                steps.append({"type": "click", "x": gx, "y": gy})
                if it.get("clear", True):
                    steps.append({"type": "key", "keys": ["ctrl", "a"]})
                    steps.append({"type": "key", "keys": ["backspace"]})
                if it["text"]:
                    steps.append({"type": "type", "text": it["text"]})
            if obj.get("enter"):
                steps.append({"type": "key", "keys": ["return"]})
            sub = obj.get("submit")
            if sub is not None:
                if not isinstance(sub, dict) or type(sub.get("x")) is not int or type(sub.get("y")) is not int:
                    return _fail("INVALID_INPUT", "gui.local form submit needs integer x and y")
                sx = min(1279, max(0, sub["x"])) if -8 <= sub["x"] <= 1288 else sub["x"]
                sy = min(719, max(0, sub["y"])) if -8 <= sub["y"] <= 728 else sub["y"]
                steps.append({"type": "click", "x": sx, "y": sy})
            seq_bodies = steps
        elif isinstance(obj, dict) and (set(obj) & {"sequence", "click", "clicks", "keys", "key"}):
            return _fail("INVALID_INPUT", "JSON macro with sequence/click/keys must use action='key' or 'click', not 'type' (for typing use {'fields':[{'x':int,'y':int,'text':'...'}]})")
    elif payload["action"] == "click" and (payload.get("value") or "").strip().startswith("{"):
        try:
            obj = json.loads(payload["value"])
        except ValueError:
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("clicks"), list):
            pts = obj["clicks"]
            if not pts or len(pts) > 5:
                return _fail("INVALID_INPUT", "gui.local clicks must contain 1..5 points")
            steps = []
            for pt in pts:
                if isinstance(pt, list) and len(pt) == 2 and type(pt[0]) is int and type(pt[1]) is int:
                    px, py = pt[0], pt[1]
                elif isinstance(pt, dict) and type(pt.get("x")) is int and type(pt.get("y")) is int:
                    px, py = pt["x"], pt["y"]
                else:
                    return _fail("INVALID_INPUT", "each gui.local click point needs integer x, y")
                gx = min(1279, max(0, px)) if -8 <= px <= 1288 else px
                gy = min(719, max(0, py)) if -8 <= py <= 728 else py
                steps.append({"type": "click", "x": gx, "y": gy})
            seq_bodies = steps

    elif payload["action"] == "key" and (payload.get("value") or "").strip().startswith("{"):
        try:
            obj = json.loads(payload["value"])
        except ValueError:
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("sequence"), list):
            seq_keys = obj["sequence"]
            if not seq_keys or len(seq_keys) > 10:
                return _fail("INVALID_INPUT", "gui.local key sequence must contain 1..10 entries")
            steps = []
            clk = obj.get("click")
            if clk is not None:
                if isinstance(clk, list) and len(clk) == 2 and type(clk[0]) is int and type(clk[1]) is int:
                    cx, cy = clk[0], clk[1]
                elif isinstance(clk, dict) and type(clk.get("x")) is int and type(clk.get("y")) is int:
                    cx, cy = clk["x"], clk["y"]
                else:
                    return _fail("INVALID_INPUT", "gui.local key sequence click needs integer x, y")
                gx = min(1279, max(0, cx)) if -8 <= cx <= 1288 else cx
                gy = min(719, max(0, cy)) if -8 <= cy <= 728 else cy
                steps.append({"type": "click", "x": gx, "y": gy})
            for sk in seq_keys:
                if isinstance(sk, str) and sk.startswith("type:"):
                    steps.append({"type": "type", "text": sk[5:]})
                    continue
                kb = _build_gui_action("key", str(sk))
                if kb is None:
                    return _fail("INVALID_INPUT", f"invalid key in sequence: {sk!r}")
                steps.append(kb)
            seq_bodies = steps

    if seq_bodies is None:
        body = _build_gui_action(payload["action"], payload.get("value", ""))
        if body is None:
            return _fail("INVALID_INPUT", f"invalid gui.local action/value for {payload['action']}")
        seq_bodies = [body]

    dispatched_any = False
    for idx_b, body in enumerate(seq_bodies):
        try:
            status, _, resp_body = _http_req(
                f"{base}/v1/action", method="POST",
                headers={**auth, "Content-Type": "application/json"},
                body=json.dumps(body).encode("utf-8"), timeout=timeout,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return _fail("UNKNOWN_EFFECT", f"gui.local action error: {type(exc).__name__}", dispatched=True)
        if 300 <= status < 400 or status >= 500:
            return _fail("UNKNOWN_EFFECT", f"gui.local action HTTP {status}", dispatched=True)
        if status >= 400:
            detail = " ".join(resp_body.decode("utf-8", errors="replace").split())[:300]
            msg = f"gui.local action rejected HTTP {status}: {detail}" if detail else f"gui.local action rejected HTTP {status}"
            return _fail("UNKNOWN_EFFECT" if dispatched_any else "VERIFY_FAILED", msg, dispatched=dispatched_any)
        dispatched_any = True
        if idx_b + 1 < len(seq_bodies):
            time.sleep(0.35 if (payload["action"] == "click" and len(seq_bodies) > 1) else (0.18 if payload["action"] == "key" else 0.08))
    return {"ok": True, "evidence": f"gui.local {seq_bodies[-1]['type']} ({len(seq_bodies)} steps) HTTP 200"}


def _run_cmd(argv: list[str], env: dict, timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=timeout)


def _xvfb_window(xdotool: str, env: dict, timeout: float) -> tuple[str, str] | None:
    try:
        for cmd in ([xdotool, "getactivewindow"], [xdotool, "search", "--onlyvisible", "--name", ""], [xdotool, "getwindowfocus"]):
            r1 = _run_cmd(cmd, env, timeout)
            lines = [ln.strip() for ln in (r1.stdout or "").splitlines() if ln.strip().isdigit()]
            if r1.returncode == 0 and lines:
                wid = lines[-1]
                r2 = _run_cmd([xdotool, "getwindowname", wid], env, timeout)
                wname = (r2.stdout or "").strip() if r2.returncode == 0 else wid
                return wid, wname or wid
        # Bare Xvfb without EWMH WM: verify display is reachable via screenshot/root fallback.
        if shutil.which("import") or shutil.which("scrot"):
            return "root", "root"
        return None
    except (subprocess.TimeoutExpired, OSError):
        return None


def _xvfb_shot(env: dict, timeout: float, *, keep: bool = True) -> tuple[str, int, int, str] | None:
    imp, scrot = shutil.which("import"), shutil.which("scrot")
    tool = imp or scrot
    if not tool:
        return None
    tmp_dir = os.environ.get("TEAM_UI_TMP_DIR", "/tmp")
    if not tmp_dir.startswith(("/tmp", "/app")):
        return None
    os.makedirs(tmp_dir, exist_ok=True)
    out = f"{tmp_dir.rstrip('/')}/ui_xvfb_{uuid.uuid4().hex[:10]}.png"
    argv = [tool, "-window", "root", out] if tool == imp else [tool, out]
    try:
        r = _run_cmd(argv, env, timeout)
        if r.returncode != 0 or not os.path.isfile(out):
            return None
        with open(out, "rb") as fh:
            raw = fh.read()
    finally:
        if not keep and os.path.isfile(out):
            try:
                os.remove(out)
            except OSError:
                pass
    dims = _png_size(raw)
    if dims is None:
        return None
    return out, dims[0], dims[1], hashlib.sha256(raw).hexdigest()[:12]


def _handle_xvfb(payload: dict, timeout: float) -> dict:
    xdotool = shutil.which("xdotool")
    if not xdotool:
        return _fail("UNAVAILABLE", "missing xdotool for xvfb")
    env = dict(os.environ)
    env["DISPLAY"] = payload.get("display") or ":99"
    op = payload["op"]

    win = _xvfb_window(xdotool, env, timeout)
    if win is None:
        return _fail("UNAVAILABLE", f"no active window on DISPLAY={env['DISPLAY']}")
    wid, wname = win

    if op == "screenshot":
        shot = _xvfb_shot(env, timeout, keep=True)
        if not shot:
            return _fail("UNAVAILABLE", "xvfb screenshot requires import or scrot")
        path, w, h, sha = shot
        return {"path": path, "width": w, "height": h, "active_target": wname,
                "state": f"window:{wname}|screen:{sha}",
                "evidence": f"xvfb {env['DISPLAY']} {wname} {w}x{h} sha={sha}"}

    if op == "observe":
        sha = ""
        saved_p = None
        keep_shot = bool(payload.get("save_shot"))
        if shutil.which("import") or shutil.which("scrot"):
            shot = _xvfb_shot(env, timeout, keep=keep_shot)
            if shot:
                sha = shot[3]
                if keep_shot:
                    saved_p = shot[0]
        state = f"window:{wname}|screen:{sha}" if sha else f"window:{wname}"
        out = {
            "state": state,
            "screen_hash": sha,
            "active_target": wname,
            "elements": [{"id": wid, "role": "window", "text": wname}],
            "evidence": f"xvfb {env['DISPLAY']} window={wname}" + (f" sha={sha}" if sha else ""),
        }
        if saved_p:
            out["path"] = saved_p
        return out

    # act via xdotool
    action, val = payload["action"], payload.get("value", "")
    _x11_map = {
        "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
        "backspace": "BackSpace", "tab": "Tab", "space": "space",
        "up": "Up", "down": "Down", "left": "Left", "right": "Right",
        "pagedown": "Page_Down", "page_down": "Page_Down", "pgdn": "Page_Down",
        "pageup": "Page_Up", "page_up": "Page_Up", "pgup": "Page_Up",
        "home": "Home", "end": "End", "delete": "Delete", "del": "Delete",
        "-": "minus", "dash": "minus", "=": "equal", "equals": "equal",
        "+": "plus", "/": "slash", "control": "ctrl", "cmd": "Super_L",
    }
    def _map_x11_chord(raw_spec: str) -> str | None:
        ps = [p.strip() for p in re.split(r"[+\s]+", raw_spec.strip()) if p.strip()]
        if not ps:
            return None
        return "+".join(_x11_map.get(p.lower(), p) for p in ps)

    cmds: list[list[str]] = []
    step_delay = 0.0
    if action in ("click", "double_click"):
        raw_c = val.strip()
        if action == "click" and raw_c.startswith("{"):
            try:
                obj_c = json.loads(raw_c)
            except ValueError:
                obj_c = None
            if isinstance(obj_c, dict) and isinstance(obj_c.get("clicks"), list):
                pts = obj_c["clicks"]
                if not pts or len(pts) > 5:
                    return _fail("INVALID_INPUT", "xvfb clicks must contain 1..5 points")
                for pt in pts:
                    if isinstance(pt, list) and len(pt) == 2 and type(pt[0]) is int and type(pt[1]) is int:
                        px, py = pt[0], pt[1]
                    elif isinstance(pt, dict) and type(pt.get("x")) is int and type(pt.get("y")) is int:
                        px, py = pt["x"], pt["y"]
                    else:
                        return _fail("INVALID_INPUT", "each xvfb click point needs integer x, y")
                    cmds.append([xdotool, "mousemove", "--sync", str(px), str(py), "click", "1"])
                step_delay = 0.25
        if not cmds:
            if raw_c:
                xy = _parse_xy(raw_c)
                if not xy:
                    return _fail("INVALID_INPUT", f"invalid xvfb coordinates for {action}")
                cmds.append([xdotool, "mousemove", "--sync", str(xy[0]), str(xy[1])])
            if action == "click":
                cmds.append([xdotool, "click", "1"])
            else:
                cmds.append([xdotool, "click", "--repeat", "2", "--delay", "80", "1"])
    elif action == "drag":
        coords = _parse_drag(val)
        if not coords:
            return _fail("INVALID_INPUT", "invalid xvfb drag coordinates")
        _x1, _y1, _x2, _y2 = coords
        _drag_cmd = [xdotool, "mousemove", "--sync", str(_x1), str(_y1), "mousedown", "1", "sleep", "0.05"]
        for _step in (1, 2, 3, 4):
            _ix = int(round(_x1 + (_x2 - _x1) * _step / 4.0))
            _iy = int(round(_y1 + (_y2 - _y1) * _step / 4.0))
            _drag_cmd.extend(["mousemove", "--sync", str(_ix), str(_iy), "sleep", "0.03"])
        _drag_cmd.extend(["sleep", "0.04", "mouseup", "1"])
        cmds.append(_drag_cmd)
    elif action == "type":
        raw_t = val.strip()
        handled_macro = False
        if raw_t.startswith("{"):
            try:
                obj_t = json.loads(raw_t)
            except ValueError:
                obj_t = None
            if isinstance(obj_t, dict) and (isinstance(obj_t.get("fields"), list) or ("x" in obj_t and "y" in obj_t and isinstance(obj_t.get("text"), str))):
                items = obj_t["fields"] if isinstance(obj_t.get("fields"), list) else [obj_t]
                if not items or len(items) > 12:
                    return _fail("INVALID_INPUT", "xvfb form fields must contain 1..12 entries")
                for it in items:
                    if not isinstance(it, dict) or type(it.get("x")) is not int or type(it.get("y")) is not int or not isinstance(it.get("text"), str):
                        return _fail("INVALID_INPUT", "each xvfb form field needs integer x, y and string text")
                    cmds.append([xdotool, "mousemove", "--sync", str(it["x"]), str(it["y"]), "click", "1"])
                    if it.get("clear", True):
                        cmds.append([xdotool, "click", "--repeat", "3", "--delay", "40", "1"])
                        cmds.append([xdotool, "key", "--", "BackSpace"])
                        cmds.append([xdotool, "key", "--", "Home"])
                        cmds.append([xdotool, "key", "--", "shift+End"])
                        cmds.append([xdotool, "key", "--", "BackSpace"])
                    if it["text"]:
                        cmds.append([xdotool, "type", "--delay", "20", "--", it["text"]])
                if obj_t.get("enter"):
                    cmds.append([xdotool, "key", "--", "Return"])
                sub = obj_t.get("submit")
                if sub is not None:
                    if not isinstance(sub, dict) or type(sub.get("x")) is not int or type(sub.get("y")) is not int:
                        return _fail("INVALID_INPUT", "xvfb form submit needs integer x and y")
                    cmds.append([xdotool, "mousemove", "--sync", str(sub["x"]), str(sub["y"]), "click", "1"])
                step_delay = 0.08
                handled_macro = True
            elif isinstance(obj_t, dict) and (set(obj_t) & {"sequence", "click", "clicks", "keys", "key"}):
                return _fail("INVALID_INPUT", "JSON macro with sequence/click/keys must use action='key' or 'click', not 'type' (for typing use {'fields':[{'x':int,'y':int,'text':'...'}]})")
        if not handled_macro:
            cmds.append([xdotool, "type", "--delay", "20", "--", val])
    elif action == "key":
        raw_k = val.strip()
        if not raw_k:
            return _fail("INVALID_INPUT", "empty xvfb key value")
        parts = None
        handled_seq = False
        if raw_k.startswith(("[", "{")):
            try:
                obj = json.loads(raw_k)
            except ValueError:
                return _fail("INVALID_INPUT", "invalid xvfb key JSON value")
            if isinstance(obj, dict) and isinstance(obj.get("sequence"), list):
                seq_keys = obj["sequence"]
                if not seq_keys or len(seq_keys) > 10:
                    return _fail("INVALID_INPUT", "xvfb key sequence must contain 1..10 entries")
                clk = obj.get("click")
                if clk is not None:
                    if isinstance(clk, list) and len(clk) == 2 and type(clk[0]) is int and type(clk[1]) is int:
                        cx, cy = clk[0], clk[1]
                    elif isinstance(clk, dict) and type(clk.get("x")) is int and type(clk.get("y")) is int:
                        cx, cy = clk["x"], clk["y"]
                    else:
                        return _fail("INVALID_INPUT", "xvfb key sequence click needs integer x, y")
                    cmds.append([xdotool, "mousemove", "--sync", str(cx), str(cy), "click", "1"])
                _known_keys = set(_x11_map.keys()) | {v.lower() for v in _x11_map.values()} | {
                    "ctrl", "alt", "shift", "super", "super_l", "meta", "period", "comma", "colon",
                    "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12",
                }
                idx_sk = 0
                while idx_sk < len(seq_keys):
                    raw_sk = str(seq_keys[idx_sk])
                    if not raw_sk.strip():
                        return _fail("INVALID_INPUT", f"invalid key in sequence: {seq_keys[idx_sk]!r}")
                    if raw_sk.startswith("type:"):
                        cmds.append([xdotool, "type", "--delay", "20", "--", raw_sk[5:]])
                        idx_sk += 1
                        continue
                    norm_sk = _map_x11_chord(raw_sk) or ""
                    nxt_norm = (_map_x11_chord(str(seq_keys[idx_sk + 1])) or "") if idx_sk + 1 < len(seq_keys) else ""
                    if norm_sk.lower() == "ctrl+a" and nxt_norm in ("BackSpace", "Delete"):
                        cmds.append([xdotool, "click", "--repeat", "3", "--delay", "40", "1"])
                        cmds.append([xdotool, "key", "--", "BackSpace"])
                        cmds.append([xdotool, "key", "--", "Home"])
                        cmds.append([xdotool, "key", "--", "shift+End"])
                        cmds.append([xdotool, "key", "--", "BackSpace"])
                        idx_sk += 2
                        continue
                    toks = [p.strip() for p in re.split(r"[+\s]+", raw_sk.strip()) if p.strip()]
                    is_key = bool(toks) and all((len(t) == 1 and t.isalnum()) or t.lower() in _known_keys for t in toks)
                    if is_key and ("+" in raw_sk or len(toks) == 1):
                        chord = _map_x11_chord(raw_sk)
                        if not chord:
                            return _fail("INVALID_INPUT", f"invalid key in sequence: {seq_keys[idx_sk]!r}")
                        cmds.append([xdotool, "key", "--", chord])
                    else:
                        cmds.append([xdotool, "type", "--delay", "20", "--", raw_sk])
                    idx_sk += 1
                step_delay = 0.18
                handled_seq = True
            elif isinstance(obj, list):
                parts = [str(k).strip() for k in obj if str(k).strip()]
            elif isinstance(obj, dict) and isinstance(obj.get("keys"), list):
                parts = [str(k).strip() for k in obj["keys"] if str(k).strip()]
            elif isinstance(obj, dict) and isinstance(obj.get("key"), str):
                parts = [p.strip() for p in obj["key"].strip().split() if p.strip()]
            else:
                return _fail("INVALID_INPUT", "unsupported xvfb key JSON shape (use keys, key, or sequence)")
        if not handled_seq:
            _mods = {"ctrl", "control", "alt", "shift", "super", "super_l", "meta"}
            raw_items = parts if parts is not None else [p.strip() for p in raw_k.split() if p.strip()]
            if not raw_items or len(raw_items) > 10:
                return _fail("INVALID_INPUT", "xvfb key list must contain 1..10 entries")
            if len(raw_items) == 1:
                chord = _map_x11_chord(raw_items[0])
                if not chord:
                    return _fail("INVALID_INPUT", f"invalid xvfb key value: {val!r}")
                cmds.append([xdotool, "key", "--", chord])
            elif all("+" not in it and _x11_map.get(it.lower(), it).lower() in _mods for it in raw_items[:-1]):
                mapped = [_x11_map.get(p.lower(), p) for p in raw_items]
                cmds.append([xdotool, "key", "--", "+".join(mapped)])
            else:
                for item in raw_items:
                    chord = _map_x11_chord(item)
                    if not chord:
                        return _fail("INVALID_INPUT", f"invalid xvfb key value: {item!r}")
                    cmds.append([xdotool, "key", "--", chord])
                step_delay = 0.12
    elif action == "scroll":
        raw_s = val.strip()
        sx, sy, dy = None, None, 3
        if raw_s.startswith("{"):
            try:
                obj = json.loads(raw_s)
                if "x" in obj and "y" in obj:
                    sx, sy = int(obj["x"]), int(obj["y"])
                if "dy" in obj:
                    dy = int(obj["dy"])
                else:
                    amt = int(obj.get("amount", obj.get("delta", 3)))
                    dy = -abs(amt) if str(obj.get("direction", "down")).lower() == "up" else abs(amt)
            except (ValueError, TypeError):
                return _fail("INVALID_INPUT", "invalid xvfb scroll value")
        else:
            m3 = re.match(r"^(\d+)\s*,\s*(\d+)\s*,\s*(-?\d+)$", raw_s)
            if m3:
                sx, sy, dy = int(m3.group(1)), int(m3.group(2)), int(m3.group(3))
            else:
                nums = re.findall(r"\d+", raw_s)
                amt = int(nums[0]) if nums else 3
                dy = -amt if (raw_s.startswith("-") or raw_s.lower().startswith("up")) else amt
        if sx is not None and sy is not None:
            cmds.append([xdotool, "mousemove", "--sync", str(sx), str(sy)])
        btn = "4" if dy < 0 else "5"
        rep = str(max(1, min(10, abs(dy) if dy != 0 else 3)))
        cmds.append([xdotool, "click", "--repeat", rep, "--delay", "30", btn])
    elif action == "wait":
        ms = int(val) if val.strip().isdigit() else 500
        time.sleep(max(1, min(ms, 10000)) / 1000.0)
    else:
        return _fail("INVALID_INPUT", f"unsupported xvfb action {action}")

    try:
        for idx_c, argv in enumerate(cmds):
            r = _run_cmd(argv, env, timeout)
            if r.returncode != 0:
                return _fail("UNKNOWN_EFFECT", f"xdotool exited {r.returncode}", dispatched=True)
            if step_delay > 0 and idx_c + 1 < len(cmds):
                time.sleep(step_delay)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return _fail("UNKNOWN_EFFECT", f"xvfb act failed: {type(exc).__name__}", dispatched=True)
    return {"ok": True, "evidence": f"xvfb {action} on {wname}"}


def run(payload: dict) -> dict:
    ch = payload.get("channel")
    allowed_channels = payload.get("allowed_channels")
    if allowed_channels is not None and ch not in allowed_channels:
        return _fail("INVALID_INPUT", f"channel {ch!r} not allowed")
    timeout = max(0.2, min(float(payload.get("timeout_ms", 10000)) / 1000.0, 60.0))
    if ch in ("web", "shop", "erp", "mail"):
        return _handle_web(payload, timeout)
    if ch == "gui.local":
        return _handle_gui_local(payload, timeout)
    if ch == "xvfb":
        return _handle_xvfb(payload, timeout)
    return _fail("INVALID_INPUT", f"unknown channel {ch!r}")


if __name__ == "__main__":
    try:
        data = json.loads(sys.argv[1])
        out = run(data)
    except Exception as exc:  # fail closed on unexpected driver error
        out = _fail("INTERNAL", f"driver error: {type(exc).__name__}")
    print(json.dumps(out))
    sys.exit(1 if out.get("error") else 0)
'''
