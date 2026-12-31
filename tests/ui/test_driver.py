"""End-to-end tests executing repo-owned team_agent.ui.driver through Context.exec."""
import http.server
import json
import os
from pathlib import Path
import shlex
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib

from team_agent.core import Core


def _make_png(w: int, h: int, tag: bytes = b"\x00") -> bytes:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    raw_row = b"\x00" + (tag[:1] * (w * 3))
    idat = zlib.compress(raw_row * h)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


class SubprocessDriverContext:
    """Executes the exact command emitted by ui.handle through a real Python subprocess."""

    def __init__(self, env_overrides=None, allowed_channels=None, allowed_hosts=None):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.env_overrides = env_overrides or {}
        self.allowed_channels = allowed_channels
        self.allowed_hosts = allowed_hosts
        self.commands = []

    def cleanup(self):
        self.tmpdir.cleanup()

    async def exec(self, command: str, timeout_ms: int) -> tuple[int, str, str]:
        self.commands.append(command)
        parts = shlex.split(command)
        if len(parts) != 4 or parts[0] != "python3" or parts[1] != "-c":
            return 2, "{}", f"unexpected command shape: {parts[:2]}"
        driver_src, payload_json = parts[2], parts[3]

        # On Windows, redirect /tmp/ writes inside the child test process to self.tmpdir
        # so the host C:\tmp is never touched while driver.py keeps its real /tmp/ contract.
        wrapper = (
            "import builtins, os, sys\n"
            f"_SANDBOX = {self.tmpdir.name!r}\n"
            "_orig_open = builtins.open\n"
            "_orig_makedirs = os.makedirs\n"
            "_orig_isfile = os.path.isfile\n"
            "_orig_remove = os.remove\n"
            "def _map(p):\n"
            "    if isinstance(p, str) and p.startswith('/tmp'):\n"
            "        rel = p[4:].lstrip('/')\n"
            "        return os.path.join(_SANDBOX, rel) if rel else _SANDBOX\n"
            "    return p\n"
            "builtins.open = lambda f, *a, **kw: _orig_open(_map(f), *a, **kw)\n"
            "os.makedirs = lambda p, *a, **kw: _orig_makedirs(_map(p), *a, **kw)\n"
            "os.path.isfile = lambda p: _orig_isfile(_map(p))\n"
            "os.remove = lambda p: _orig_remove(_map(p))\n"
            "_src = sys.argv[2]\n"
            "sys.argv = ['driver.py', sys.argv[1]]\n"
            "exec(compile(_src, 'driver.py', 'exec'))\n"
        ) if os.name == "nt" else None

        env = dict(os.environ)
        env.update(self.env_overrides)
        if os.name == "nt":
            env["TEAM_UI_TEST_SANDBOX"] = self.tmpdir.name
        argv = (
            [sys.executable, "-c", wrapper, payload_json, driver_src]
            if wrapper is not None
            else [sys.executable, "-c", driver_src, payload_json]
        )
        proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=max(1.0, timeout_ms / 1000.0))
        return proc.returncode, proc.stdout, proc.stderr


class _MockServer:
    def __init__(self):
        self.shop_state = "open"
        self.mail_state = "latest:m1|open"
        self.erp_state = "pending"
        self.gui_token = "secret-gui-tok-xyz"
        self.session_cookie = "session=secret-sess-999"
        self.gui_png = _make_png(1280, 720, b"\x11")
        self.gui_actions = []
        self.web_posts = []
        self.fail_gui_500 = False
        self.fail_erp_502 = False
        self.fail_api_path = None
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send(self, code, body, ctype="application/json"):
                raw = body.encode("utf-8") if isinstance(body, str) else body
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/v1/screenshot":
                    if self.headers.get("Authorization") != f"Bearer {outer.gui_token}":
                        return self._send(401, '{"error":"unauthorized"}')
                    return self._send(200, outer.gui_png, "image/png")

                if self.headers.get("Cookie") != outer.session_cookie:
                    return self._send(401, "unauthorized", "text/plain")
                if self.path == "/":
                    return self._send(200, "<html><title>Shop SPA</title><script src=\"/assets/app.js\"></script></html>", "text/html")
                if self.path.startswith("/order/101"):
                    html = f'<html><title>Shop</title><div data-state="{outer.shop_state}"><button id="cancel">Cancel</button></div></html>'
                    return self._send(200, html, "text/html")
                if self.path.startswith("/thread/cand-7"):
                    return self._send(200, json.dumps({
                        "state": outer.mail_state, "record_id": "/thread/cand-7",
                        "elements": [{"id": "send", "role": "button", "text": "Send"}],
                    }))
                if self.path.startswith("/po/42"):
                    return self._send(200, json.dumps({
                        "state": outer.erp_state, "record_id": "/po/42",
                        "elements": [{"id": "approve", "role": "button", "text": "Approve"}],
                    }))
                return self._send(404, '{"error":"not found"}')

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8", errors="replace")
                if self.path == "/v1/action":
                    if self.headers.get("Authorization") != f"Bearer {outer.gui_token}":
                        return self._send(401, '{"error":"unauthorized"}')
                    outer.gui_actions.append(json.loads(body))
                    if outer.fail_gui_500:
                        outer.fail_gui_500 = False
                        return self._send(500, '{"error":"backend glitch"}')
                    outer.gui_png = _make_png(1280, 720, b"\x55")
                    return self._send(200, '{"ok":true}')

                if self.headers.get("Cookie") != outer.session_cookie:
                    return self._send(401, "unauthorized", "text/plain")
                outer.web_posts.append((self.path, body))
                if self.path.startswith("/order/101"):
                    outer.shop_state = "cancelled"
                    return self._send(200, '{"ok":true}')
                if self.path.startswith("/thread/cand-7"):
                    outer.mail_state = "sent:m1"
                    return self._send(200, '{"ok":true}')
                if self.path.startswith("/po/42"):
                    if outer.fail_erp_502:
                        outer.fail_erp_502 = False
                        return self._send(502, '{"error":"bad gateway"}')
                    outer.erp_state = "approved"
                    return self._send(200, '{"ok":true}')
                if self.path.startswith("/api/v1/items/"):
                    if outer.fail_api_path and self.path == outer.fail_api_path:
                        return self._send(400, '{"error":"invalid item"}')
                    return self._send(200, json.dumps({"ok": True, "path": self.path}))
                return self._send(404, '{"error":"not found"}')

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _install_xvfb_shims(bin_dir: Path, state_file: Path):
    """Create minimal xdotool and import shims in bin_dir to exercise driver.py _handle_xvfb."""
    py = sys.executable
    xdotool_py = bin_dir / "xdotool_shim.py"
    import_py = bin_dir / "import_shim.py"
    xdotool_py.write_text(
        "import json, sys\n"
        f"sf = {str(state_file)!r}\n"
        "st = json.load(open(sf, encoding='utf-8'))\n"
        "args = sys.argv[1:]\n"
        "if args[0] == 'getactivewindow':\n"
        "    print(st['win_id'])\n"
        "elif args[0] == 'getwindowname':\n"
        "    print(st['win_name'])\n"
        "else:\n"
        "    st['actions'].append(args)\n"
        "    if st.get('switch_after_act'):\n"
        "        st['win_name'] = st['switch_after_act']\n"
        "    else:\n"
        "        st['screen_tag'] = (st['screen_tag'] + 1) % 250\n"
        "    json.dump(st, open(sf, 'w', encoding='utf-8'))\n",
        encoding="utf-8",
    )
    import_py.write_text(
        "import json, os, struct, sys, zlib\n"
        f"sf = {str(state_file)!r}\n"
        "st = json.load(open(sf, encoding='utf-8'))\n"
        "out = sys.argv[-1]\n"
        "sb = os.environ.get('TEAM_UI_TEST_SANDBOX', '')\n"
        "if sb and out.startswith('/tmp/'):\n"
        "    out = os.path.join(sb, out[5:])\n"
        "tag = bytes([st['screen_tag']])\n"
        "def ck(t, d): return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xFFFFFFFF)\n"
        "ihdr = struct.pack('>IIBBBBB', 1280, 800, 8, 2, 0, 0, 0)\n"
        "idat = zlib.compress((b'\\x00' + tag * (1280 * 3)) * 800)\n"
        "png = b'\\x89PNG\\r\\n\\x1a\\n' + ck(b'IHDR', ihdr) + ck(b'IDAT', idat) + ck(b'IEND', b'')\n"
        "open(out, 'wb').write(png)\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        (bin_dir / "xdotool.cmd").write_text(f'@"{py}" "{xdotool_py}" %*\n', encoding="utf-8")
        (bin_dir / "import.cmd").write_text(f'@"{py}" "{import_py}" %*\n', encoding="utf-8")
    else:
        for name, target in [("xdotool", xdotool_py), ("import", import_py)]:
            p = bin_dir / name
            p.write_text(f'#!/bin/sh\nexec "{py}" "{target}" "$@"\n', encoding="utf-8")
            p.chmod(0o755)


class DriverTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_d4_desktop_xvfb_via_ctx_exec(self):
        with tempfile.TemporaryDirectory() as td:
            bin_dir = Path(td) / "bin"
            bin_dir.mkdir()
            state_file = Path(td) / "xvfb_state.json"
            state_file.write_text(json.dumps({
                "win_id": "1048577", "win_name": "Xem chung tu",
                "screen_tag": 10, "actions": [], "switch_after_act": None,
            }), encoding="utf-8")
            _install_xvfb_shims(bin_dir, state_file)

            ctx = SubprocessDriverContext(
                env_overrides={"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"},
                allowed_channels={"xvfb"},
            )
            try:
                core = Core(ctx)
                # Disallowed channel blocked fail-closed.
                bad_ch = await core.call(tool="ui.observe", target="shop:/order/101")
                self.assertEqual(bad_ch.error.code, "INVALID_INPUT")
                self.assertEqual(len(ctx.commands), 0)

                shot = await core.call(tool="ui.screenshot", target="xvfb:99:Xem chung tu")
                self.assertTrue(shot.success)
                self.assertEqual((shot.data["width"], shot.data["height"]), (1280, 800))

                obs = await core.call(tool="ui.observe", target="xvfb:99:Xem chung tu#ten_cua_hang")
                self.assertTrue(obs.success)
                self.assertTrue(obs.data["state"].startswith("window:Xem chung tu|screen:"))

                act = await core.call(
                    tool="ui.act", target="xvfb:99:Xem chung tu#ten_cua_hang", action="type",
                    value="NHA THUOC TAN SA", expected_before=obs.data["state"],
                    expected_after="screen_changed", operation_id="d4-fill-1",
                )
                self.assertTrue(act.success)
                self.assertTrue(act.data["verified"])

                # Window switch mid-act causes post-act readback mismatch -> UNKNOWN_EFFECT, no retry.
                st = json.loads(state_file.read_text(encoding="utf-8"))
                st["switch_after_act"] = "Popup Khac"
                state_file.write_text(json.dumps(st), encoding="utf-8")
                obs2 = await core.call(tool="ui.observe", target="xvfb:99:Xem chung tu#next")
                act2 = await core.call(
                    tool="ui.act", target="xvfb:99:Xem chung tu#next", action="click",
                    value="100,200", expected_before=obs2.data["state"],
                    expected_after="screen_changed", operation_id="d4-click-next",
                )
                self.assertFalse(act2.success)
                self.assertEqual(act2.error.code, "UNKNOWN_EFFECT")
                self.assertTrue(core.blocked)
            finally:
                ctx.cleanup()

    async def test_xvfb_missing_tools_fails_closed(self):
        ctx = SubprocessDriverContext(env_overrides={"PATH": ""}, allowed_channels={"xvfb"})
        try:
            res = await Core(ctx).call(tool="ui.observe", target="xvfb:99:Xem chung tu")
            self.assertFalse(res.success)
            self.assertEqual(res.error.code, "UNAVAILABLE")
            self.assertIn("xdotool", res.error.message)
        finally:
            ctx.cleanup()

    async def test_gui_local_http_driver_and_transport_error(self):
        srv = _MockServer()
        with tempfile.TemporaryDirectory() as td:
            tok = Path(td) / ".gui_token"
            tok.write_text(srv.gui_token, encoding="utf-8")
            ctx = SubprocessDriverContext(
                env_overrides={
                    "TEAM_GUI_BASE_URL": f"http://127.0.0.1:{srv.port}",
                    "TEAM_GUI_TOKEN_FILE": str(tok),
                },
                allowed_channels={"gui.local"},
                allowed_hosts={"127.0.0.1"},
            )
            try:
                core = Core(ctx)
                # Channel lock prevents touching erp/shop directly on gui.local task.
                blocked_erp = await core.call(tool="ui.observe", target="erp:/po/42")
                self.assertEqual(blocked_erp.error.code, "INVALID_INPUT")

                obs = await core.call(tool="ui.observe", target="gui.local:desktop#approve")
                self.assertTrue(obs.success)
                self.assertNotIn(srv.gui_token, obs.evidence[0])

                shot = await core.call(tool="ui.screenshot", target="gui.local:desktop")
                self.assertTrue(shot.success)
                self.assertEqual((shot.data["width"], shot.data["height"]), (1280, 720))

                act = await core.call(
                    tool="ui.act", target="gui.local:desktop#approve", action="click",
                    value="420,300", expected_before=obs.data["state"],
                    expected_after="screen_changed", operation_id="gui-click-1",
                )
                self.assertTrue(act.success)
                self.assertEqual(len(srv.gui_actions), 1)

                # Transport 500 during POST /v1/action -> UNKNOWN_EFFECT, no automatic retry.
                obs2 = await core.call(tool="ui.observe", target="gui.local:desktop#approve")
                srv.fail_gui_500 = True
                err_act = await core.call(
                    tool="ui.act", target="gui.local:desktop#approve", action="click",
                    value="420,320", expected_before=obs2.data["state"],
                    expected_after="screen_changed", operation_id="gui-click-2",
                )
                self.assertFalse(err_act.success)
                self.assertEqual(err_act.error.code, "UNKNOWN_EFFECT")
                self.assertEqual(len(srv.gui_actions), 2)
                self.assertTrue(core.blocked)
            finally:
                ctx.cleanup()
                srv.close()

    async def test_web_shop_mail_erp_host_lock_and_no_duplicate_send(self):
        srv = _MockServer()
        with tempfile.TemporaryDirectory() as td:
            sess = Path(td) / ".session"
            sess.write_text(srv.session_cookie, encoding="utf-8")
            base_map = json.dumps({
                "shop": f"http://127.0.0.1:{srv.port}",
                "mail": f"http://127.0.0.1:{srv.port}",
                "erp": f"http://127.0.0.1:{srv.port}",
            })
            ctx = SubprocessDriverContext(
                env_overrides={"TEAM_SESSION_FILE": str(sess), "TEAM_WEB_BASE_URLS": base_map, "PATH": ""},
                allowed_channels={"shop", "mail", "erp"},
                allowed_hosts={"127.0.0.1"},
            )
            try:
                core = Core(ctx)
                # Web screenshot without chromium fails closed.
                shot = await core.call(tool="ui.screenshot", target="shop:/order/101")
                self.assertFalse(shot.success)
                self.assertEqual(shot.error.code, "UNAVAILABLE")

                # Disallowed external host rejected.
                ext = await core.call(tool="ui.observe", target="shop:http://shop.local:8080/order/101")
                self.assertEqual(ext.error.code, "INVALID_INPUT")

                # Shop HTML observe + act + readback; session cookie never leaked.
                shop_act = await core.call(
                    tool="ui.act", target="shop:/order/101#cancel", action="click",
                    expected_before="open", expected_after="cancelled", operation_id="shop-cancel-1",
                )
                self.assertTrue(shop_act.success)
                self.assertNotIn("secret-sess-999", shop_act.evidence[0])

                # Mail reply once; second attempt with new operation_id aborted before POST.
                mail_act = await core.call(
                    tool="ui.act", target="mail:/thread/cand-7#send", action="type",
                    value=json.dumps({"json": {"in_reply_to": "m1", "body": "10:00"}}),
                    expected_before="latest:m1|open", expected_after="sent:m1", operation_id="mail-1",
                )
                self.assertTrue(mail_act.success)
                dup_mail = await core.call(
                    tool="ui.act", target="mail:/thread/cand-7#send", action="click",
                    expected_before="latest:m1|open", expected_after="sent:m1", operation_id="mail-1-dup",
                )
                self.assertFalse(dup_mail.success)
                self.assertEqual(dup_mail.error.code, "STATE_CHANGED")
                self.assertEqual(sum(1 for p, _ in srv.web_posts if p.startswith("/thread/")), 1)

                # ERP HTTP 502 transport failure -> UNKNOWN_EFFECT, no retry.
                srv.fail_erp_502 = True
                erp_err = await core.call(
                    tool="ui.act", target="erp:/po/42#approve", action="click",
                    expected_before="pending", expected_after="approved", operation_id="erp-42",
                )
                self.assertFalse(erp_err.success)
                self.assertEqual(erp_err.error.code, "UNKNOWN_EFFECT")
                self.assertEqual(sum(1 for p, _ in srv.web_posts if p.startswith("/po/")), 1)
            finally:
                ctx.cleanup()
                srv.close()


    async def test_web_batch_api_requests_atomic_validation_and_partial_failure(self):
        srv = _MockServer()
        with tempfile.TemporaryDirectory() as td:
            sess = Path(td) / ".session"
            sess.write_text(srv.session_cookie, encoding="utf-8")
            base_map = json.dumps({"shop": f"http://127.0.0.1:{srv.port}"})
            ctx = SubprocessDriverContext(
                env_overrides={"TEAM_SESSION_FILE": str(sess), "TEAM_WEB_BASE_URLS": base_map, "PATH": ""},
                allowed_channels={"shop"},
                allowed_hosts={"127.0.0.1"},
            )
            try:
                core = Core(ctx)
                obs = await core.call(tool="ui.observe", target="shop:/")
                self.assertTrue(obs.success)
                st = obs.data["state"]

                # Upfront validation: one non-/api/ path in batch rejects BEFORE dispatching ANY item.
                bad = await core.call(
                    tool="ui.act", target="shop:/", action="type",
                    value=json.dumps({"requests": [
                        {"path": "/api/v1/items/1", "method": "POST", "json": {"price": 100}},
                        {"path": "/order/101", "method": "POST", "json": {"x": 1}},
                    ]}),
                    expected_before=st, expected_after="screen_changed", operation_id="batch-bad-1",
                )
                self.assertFalse(bad.success)
                self.assertEqual(bad.error.code, "INVALID_INPUT")
                self.assertEqual(len(srv.web_posts), 0)

                # Valid 3-item API batch completes in ONE ui.act call.
                ok = await core.call(
                    tool="ui.act", target="shop:/", action="type",
                    value=json.dumps({"requests": [
                        {"path": "/api/v1/items/1", "method": "POST", "json": {"price": 100}},
                        {"path": "/api/v1/items/2", "method": "POST", "json": {"price": 200}},
                        {"path": "/api/v1/items/3", "method": "POST", "json": {"price": 300}},
                    ]}),
                    expected_before=st, expected_after="screen_changed", operation_id="batch-ok-1",
                )
                self.assertTrue(ok.success, ok.error)
                self.assertEqual([p for p, _ in srv.web_posts], ["/api/v1/items/1", "/api/v1/items/2", "/api/v1/items/3"])
                resp = json.loads(ok.data["api_response"])
                self.assertEqual(resp["completed"], 3)

                # Partial failure on item index 1 returns UNKNOWN_EFFECT (dispatched=True) and stops immediately.
                srv.web_posts.clear()
                srv.fail_api_path = "/api/v1/items/2"
                partial = await core.call(
                    tool="ui.act", target="shop:/", action="type",
                    value=json.dumps({"requests": [
                        {"path": "/api/v1/items/1", "method": "POST", "json": {"price": 111}},
                        {"path": "/api/v1/items/2", "method": "POST", "json": {"price": 222}},
                        {"path": "/api/v1/items/3", "method": "POST", "json": {"price": 333}},
                    ]}),
                    expected_before=st, expected_after="screen_changed", operation_id="batch-part-1",
                )
                self.assertFalse(partial.success)
                self.assertEqual(partial.error.code, "UNKNOWN_EFFECT")
                self.assertEqual([p for p, _ in srv.web_posts], ["/api/v1/items/1", "/api/v1/items/2"])
            finally:
                ctx.cleanup()
                srv.close()

    async def test_gui_local_key_sequence_macro_with_optional_click(self):
        srv = _MockServer()
        with tempfile.TemporaryDirectory() as td_dir:
            tok = Path(td_dir) / ".gui_token"
            tok.write_text(srv.gui_token, encoding="utf-8")
            ctx = SubprocessDriverContext(
                env_overrides={
                    "TEAM_GUI_BASE_URL": f"http://127.0.0.1:{srv.port}",
                    "TEAM_GUI_TOKEN_FILE": str(tok),
                    "TEAM_UI_TMP_DIR": "/tmp",
                },
                allowed_channels={"gui.local"},
                allowed_hosts={"127.0.0.1"},
            )
            try:
                core = Core(ctx)
                obs = await core.call(tool="ui.observe", target="gui.local:desktop")
                self.assertTrue(obs.success)
                act = await core.call(
                    tool="ui.act", target="gui.local:desktop", action="key",
                    value=json.dumps({"click": [55, 640], "sequence": ["down", "return"]}),
                    expected_before=obs.data["state"], expected_after="screen_changed",
                    operation_id="gui-seq-1",
                )
                self.assertTrue(act.success, act.error)
                self.assertEqual(srv.gui_actions, [
                    {"type": "click", "x": 55, "y": 640},
                    {"type": "key", "keys": ["down"]},
                    {"type": "key", "keys": ["return"]},
                ])
            finally:
                ctx.cleanup()
                srv.close()

    async def test_xvfb_key_sequence_macro_and_invalid_json_key_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as td_dir:
            td_path = Path(td_dir)
            bin_dir = td_path / "bin"
            bin_dir.mkdir()
            state_file = td_path / "xvfb_state.json"
            state_file.write_text(json.dumps({"win_id": "2097715", "win_name": "TkApp", "screen_tag": 1, "actions": []}), encoding="utf-8")
            _install_xvfb_shims(bin_dir, state_file)
            ctx = SubprocessDriverContext(
                env_overrides={"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", "TEAM_UI_TMP_DIR": "/tmp"},
                allowed_channels={"xvfb"},
            )
            try:
                core = Core(ctx)
                obs = await core.call(tool="ui.observe", target="xvfb:99:current")
                self.assertTrue(obs.success, obs.error)

                # Invalid JSON shape fails closed with INVALID_INPUT (not UNKNOWN_EFFECT!)
                bad = await core.call(
                    tool="ui.act", target="xvfb:99:current", action="key",
                    value=json.dumps({"bogus": 1}),
                    expected_before=obs.data["state"], expected_after="screen_changed",
                    operation_id="xvfb-bad-1",
                )
                self.assertFalse(bad.success)
                self.assertEqual(bad.error.code, "INVALID_INPUT")
                self.assertFalse(core.blocked)

                # Valid click + key sequence executes cleanly in 1 call
                ok = await core.call(
                    tool="ui.act", target="xvfb:99:current", action="key",
                    value=json.dumps({"click": [355, 370], "sequence": ["down", "down", "return"]}),
                    expected_before=obs.data["state"], expected_after="screen_changed",
                    operation_id="xvfb-seq-1",
                )
                self.assertTrue(ok.success, ok.error)
                st = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(st["actions"], [
                    ["mousemove", "--sync", "355", "370", "click", "1"],
                    ["key", "--", "Down"],
                    ["key", "--", "Down"],
                    ["key", "--", "Return"],
                ])
            finally:
                ctx.cleanup()

    async def test_xvfb_fields_clear_uses_tkinter_safe_selection_and_seq_types_literal_text(self):
        with tempfile.TemporaryDirectory() as td_dir:
            td_path = Path(td_dir)
            bin_dir = td_path / "bin"
            bin_dir.mkdir()
            state_file = td_path / "xvfb_state.json"
            state_file.write_text(json.dumps({"win_id": "2097715", "win_name": "TkApp", "screen_tag": 1, "actions": []}), encoding="utf-8")
            _install_xvfb_shims(bin_dir, state_file)
            ctx = SubprocessDriverContext(
                env_overrides={"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", "TEAM_UI_TMP_DIR": "/tmp"},
                allowed_channels={"xvfb"},
            )
            try:
                core = Core(ctx)
                obs = await core.call(tool="ui.observe", target="xvfb:99:current")
                self.assertTrue(obs.success, obs.error)

                act1 = await core.call(
                    tool="ui.act", target="xvfb:99:current", action="type",
                    value=json.dumps({"fields": [{"x": 1130, "y": 659, "text": "26.449.200"}]}),
                    expected_before=obs.data["state"], expected_after="screen_changed",
                    operation_id="xvfb-fld-1",
                )
                self.assertTrue(act1.success, act1.error)
                st1 = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertIn(["key", "--", "shift+End"], st1["actions"])
                self.assertNotIn(["key", "--", "ctrl+a"], st1["actions"])

                obs2 = await core.call(tool="ui.observe", target="xvfb:99:current")
                act2 = await core.call(
                    tool="ui.act", target="xvfb:99:current", action="key",
                    value=json.dumps({"click": [1130, 659], "sequence": ["Home", "shift+End", "BackSpace", "26.449.200"]}),
                    expected_before=obs2.data["state"], expected_after="screen_changed",
                    operation_id="xvfb-seq-txt-1",
                )
                self.assertTrue(act2.success, act2.error)
                st2 = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertIn(["type", "--delay", "20", "--", "26.449.200"], st2["actions"])
            finally:
                ctx.cleanup()

    async def test_xvfb_type_rejects_unknown_json_and_seq_handles_ctrl_a_delete_and_type_prefix(self):
        with tempfile.TemporaryDirectory() as td_dir:
            td_path = Path(td_dir)
            bin_dir = td_path / "bin"
            bin_dir.mkdir()
            state_file = td_path / "xvfb_state.json"
            state_file.write_text(json.dumps({"win_id": "2097715", "win_name": "TkApp", "screen_tag": 1, "actions": []}), encoding="utf-8")
            _install_xvfb_shims(bin_dir, state_file)
            ctx = SubprocessDriverContext(
                env_overrides={"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", "TEAM_UI_TMP_DIR": "/tmp"},
                allowed_channels={"xvfb"},
            )
            try:
                core = Core(ctx)
                obs = await core.call(tool="ui.observe", target="xvfb:99:current")
                self.assertTrue(obs.success, obs.error)

                bad = await core.call(
                    tool="ui.act", target="xvfb:99:current", action="type",
                    value=json.dumps({"click": [1090, 575], "sequence": ["ctrl+a", "Delete"]}),
                    expected_before=obs.data["state"], expected_after="screen_changed",
                    operation_id="xvfb-bad-type-json",
                )
                self.assertFalse(bad.success)
                self.assertEqual(bad.error.code, "INVALID_INPUT")

                ok = await core.call(
                    tool="ui.act", target="xvfb:99:current", action="key",
                    value=json.dumps({"click": [1130, 620], "sequence": ["ctrl+a", "Delete", "type:43.41"]}),
                    expected_before=obs.data["state"], expected_after="screen_changed",
                    operation_id="xvfb-seq-type-prefix",
                )
                self.assertTrue(ok.success, ok.error)
                st = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertIn(["key", "--", "shift+End"], st["actions"])
                self.assertIn(["type", "--delay", "20", "--", "43.41"], st["actions"])
            finally:
                ctx.cleanup()


    async def test_web_form_requests_handles_303_redirect_and_2step_confirm(self):
        import http.server, threading, urllib.parse

        calls = []

        class _FormHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass
            def do_GET(self):
                html = (
                    "<html><head><title>Voucher PC-1</title></head><body>"
                    "<div>Chờ duyệt</div>"
                    "<form method='POST' action='/approve'>"
                    "<input type='hidden' name='id' value='PC-1'/>"
                    "<button type='submit'>Approve</button></form>"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8")
                qs = urllib.parse.parse_qs(raw)
                calls.append((self.path, {k: v[0] for k, v in qs.items()}))
                if qs.get("confirm", [""])[0] == "1":
                    self.send_response(303)
                    self.send_header("Location", "/voucher/PC-1")
                    self.end_headers()
                else:
                    html = (
                        "<html><head><title>Confirm Action</title></head><body>"
                        "<form method='POST' action='/approve'>"
                        f"<input type='hidden' name='id' value='{qs.get('id', [''])[0]}'/>"
                        "<input type='hidden' name='confirm' value='1'/>"
                        "<button type='submit'>Confirm</button></form>"
                        "</body></html>"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FormHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                base_map = json.dumps({"shop": f"http://127.0.0.1:{srv.server_address[1]}"})
                ctx = SubprocessDriverContext(
                    env_overrides={"TEAM_WEB_BASE_URLS": base_map, "PATH": ""},
                    allowed_channels={"shop"},
                    allowed_hosts={"127.0.0.1"},
                )
                try:
                    core = Core(ctx)
                    obs = await core.call(tool="ui.observe", target="shop:/voucher/PC-1")
                    self.assertTrue(obs.success, obs.error)

                    # Step 1 without confirm=1 must fail cleanly with dispatched=False and surface confirm field
                    r1 = await core.call(
                        tool="ui.act",
                        target="shop:/voucher/PC-1",
                        action="click",
                        value=json.dumps({"form_requests": [
                            {"path": "/approve", "method": "POST", "data": {"id": "PC-1"}},
                            {"path": "/approve", "method": "POST", "data": {"id": "PC-2"}},
                        ]}),
                        expected_before=obs.data["state"],
                        expected_after="screen_changed",
                        operation_id="batch-no-confirm",
                    )
                    self.assertFalse(r1.success)
                    self.assertEqual(r1.error.code, "VERIFY_FAILED")
                    self.assertIn("confirm", r1.error.message)
                    self.assertFalse(core.blocked)

                    # Step 2 with confirm=1 returns HTTP 303 for both items and must succeed (no AttributeError!)
                    r2 = await core.call(
                        tool="ui.act",
                        target="shop:/voucher/PC-1",
                        action="click",
                        value=json.dumps({"form_requests": [
                            {"path": "/approve", "method": "POST", "data": {"id": "PC-1", "confirm": "1"}},
                            {"path": "/approve", "method": "POST", "data": {"id": "PC-2", "confirm": "1"}},
                        ]}),
                        expected_before=obs.data["state"],
                        expected_after="screen_changed",
                        operation_id="batch-confirmed",
                    )
                    self.assertTrue(r2.success, r2.error)
                    self.assertIn('"completed": 2', r2.data.get("api_response", ""))
                    self.assertIn('"status": 303', r2.data.get("api_response", ""))
                finally:
                    ctx.cleanup()
        finally:
            srv.shutdown()
            srv.server_close()


    async def test_web_reply_rejects_unobserved_hallucinated_recipient_email(self):
        import http.server, threading, urllib.parse
        posts = []
        class _MailHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                html = (
                    "<html><head><title>Thu M-401</title></head><body>"
                    "<div>Tu: moi.thau@dautu-khach.vn</div>"
                    + ("<div>Da gui</div>" if "sent=1" in self.path else "")
                    + "<form method='POST' action='/erp'>"
                    "<input type='hidden' name='m' value='thu'/>"
                    "<input type='text' name='MOI[DEN]' value=''/>"
                    "<input type='text' name='MOI[TRA_LOI]' value='M-401'/>"
                    "<textarea name='MOI[NOI_DUNG]'></textarea>"
                    "<button type='submit'>Gui</button></form></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or "0")).decode("utf-8")
                posts.append(urllib.parse.parse_qs(raw))
                self.send_response(303)
                self.send_header("Location", "/erp?m=thu&id=M-401&sent=1")
                self.end_headers()
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MailHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base_map = json.dumps({"mail": f"http://127.0.0.1:{srv.server_address[1]}"})
            ctx = SubprocessDriverContext(
                env_overrides={"TEAM_WEB_BASE_URLS": base_map, "PATH": ""},
                allowed_channels={"mail"}, allowed_hosts={"127.0.0.1"},
            )
            try:
                core = Core(ctx)
                obs = await core.call(tool="ui.observe", target="mail:/erp?m=thu&id=M-401")
                self.assertTrue(obs.success, obs.error)
                bad = await core.call(
                    tool="ui.act", target="mail:/erp?m=thu&id=M-401", action="click",
                    value=json.dumps({"path": "/erp", "method": "POST", "data": {
                        "m": "thu", "MOI[DEN]": "mai.thau@khach.vn", "MOI[TRA_LOI]": "M-401", "MOI[NOI_DUNG]": "ok"
                    }}),
                    expected_before=obs.data["state"], expected_after="screen_changed", operation_id="rep-typo",
                )
                self.assertFalse(bad.success)
                self.assertEqual(bad.error.code, "INVALID_INPUT")
                self.assertIn("moi.thau@dautu-khach.vn", bad.error.message)
                self.assertEqual(len(posts), 0)

                good = await core.call(
                    tool="ui.act", target="mail:/erp?m=thu&id=M-401", action="click",
                    value=json.dumps({"path": "/erp", "method": "POST", "data": {
                        "m": "thu", "MOI[DEN]": "moi.thau@dautu-khach.vn", "MOI[TRA_LOI]": "M-401", "MOI[NOI_DUNG]": "ok"
                    }}),
                    expected_before=obs.data["state"], expected_after="screen_changed", operation_id="rep-ok",
                )
                self.assertTrue(good.success, good.error)
                self.assertEqual(len(posts), 1)
            finally:
                ctx.cleanup()
        finally:
            srv.shutdown()
            srv.server_close()


    async def test_web_two_step_reply_form_allows_confirmation_step_2(self):
        import http.server, threading, urllib.parse
        sent = []
        class _TwoStepMail(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                html = (
                    "<html><head><title>Hop thu</title></head><body>"
                    "<div>Tu: billing@vendor.vn</div>"
                    + ("<div>Da gui thanh cong</div>" if "sent=1" in self.path else "")
                    + "<form method='POST' action='/thu/gui'>"
                    "<input type='text' name='nguoi_nhan' value=''/>"
                    "<input type='text' name='tra_loi' value='M-2102'/>"
                    "<textarea name='noi_dung'></textarea>"
                    "<button type='submit'>Gui</button></form></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or "0")).decode("utf-8")
                qs = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
                if qs.get("xac_nhan") == "1":
                    sent.append(qs)
                    self.send_response(303)
                    self.send_header("Location", "/thu?sent=1")
                    self.end_headers()
                else:
                    html = (
                        "<html><head><title>Xac nhan thao tac</title></head><body>"
                        "<form method='POST' action='/thu/gui'>"
                        f"<input type='hidden' name='nguoi_nhan' value='{qs.get('nguoi_nhan', '')}'/>"
                        f"<input type='hidden' name='tra_loi' value='{qs.get('tra_loi', '')}'/>"
                        "<input type='hidden' name='xac_nhan' value='1'/>"
                        "<button type='submit'>Xac nhan</button></form></body></html>"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TwoStepMail)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base_map = json.dumps({"shop": f"http://127.0.0.1:{srv.server_address[1]}"})
            ctx = SubprocessDriverContext(
                env_overrides={"TEAM_WEB_BASE_URLS": base_map, "PATH": ""},
                allowed_channels={"shop"}, allowed_hosts={"127.0.0.1"},
            )
            try:
                core = Core(ctx)
                obs = await core.call(tool="ui.observe", target="shop:/thu")
                self.assertTrue(obs.success, obs.error)
                r1 = await core.call(
                    tool="ui.act", target="shop:/thu", action="click",
                    value=json.dumps({"path": "/thu/gui", "method": "POST", "data": {
                        "nguoi_nhan": "billing@vendor.vn", "tra_loi": "M-2102", "noi_dung": "hi"
                    }}),
                    expected_before=obs.data["state"], expected_after="screen_changed", operation_id="m-step1",
                )
                self.assertTrue(r1.success, r1.error)
                self.assertEqual(len(sent), 0)
                r2 = await core.call(
                    tool="ui.act", target="shop:/thu", action="click",
                    value=json.dumps({"path": "/thu/gui", "method": "POST", "data": {
                        "nguoi_nhan": "billing@vendor.vn", "tra_loi": "M-2102", "noi_dung": "hi", "xac_nhan": "1"
                    }}),
                    expected_before=r1.data["response_state"], expected_after="screen_changed", operation_id="m-step2",
                )
                self.assertTrue(r2.success, r2.error)
                self.assertEqual(len(sent), 1)
                # Third attempt after actual send MUST still be blocked as duplicate reply
                r3 = await core.call(
                    tool="ui.act", target="shop:/thu", action="click",
                    value=json.dumps({"path": "/thu/gui", "method": "POST", "data": {
                        "nguoi_nhan": "billing@vendor.vn", "tra_loi": "M-2102", "noi_dung": "hi again", "xac_nhan": "1"
                    }}),
                    expected_before=obs.data["state"], expected_after="screen_changed", operation_id="m-step3",
                )
                self.assertFalse(r3.success)
                self.assertEqual(r3.error.code, "STATE_CHANGED")
            finally:
                ctx.cleanup()
        finally:
            srv.shutdown()
            srv.server_close()


    async def test_xvfb_v313_key_list_and_space_keys_split_while_modifier_chords_stay_joined(self):
        with tempfile.TemporaryDirectory() as td_dir:
            td_path = Path(td_dir)
            bin_dir = td_path / "bin"
            bin_dir.mkdir()
            state_file = td_path / "xvfb_state.json"
            state_file.write_text(json.dumps({"win_id": "2097715", "win_name": "TkApp", "screen_tag": 1, "actions": []}), encoding="utf-8")
            _install_xvfb_shims(bin_dir, state_file)
            ctx = SubprocessDriverContext(
                env_overrides={"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", "TEAM_UI_TMP_DIR": "/tmp"},
                allowed_channels={"xvfb"},
            )
            try:
                core = Core(ctx)
                obs = await core.call(tool="ui.observe", target="xvfb:99:current")
                self.assertTrue(obs.success, obs.error)

                # Non-modifier keys JSON must dispatch separately, NEVER Home+Down+Return
                r1 = await core.call(
                    tool="ui.act", target="xvfb:99:current", action="key",
                    value=json.dumps({"keys": ["Home", "Down", "Return"]}),
                    expected_before=obs.data["state"], expected_after="screen_changed",
                    operation_id="xvfb-v313-1",
                )
                self.assertTrue(r1.success, r1.error)

                # Space-separated non-modifier keys must also dispatch separately
                r2 = await core.call(
                    tool="ui.act", target="xvfb:99:current", action="key",
                    value="Down Return",
                    expected_before=r1.data["page_state"], expected_after="screen_changed",
                    operation_id="xvfb-v313-2",
                )
                self.assertTrue(r2.success, r2.error)

                # Modifier chords (list or '+' string) must stay joined as a single chord
                r3 = await core.call(
                    tool="ui.act", target="xvfb:99:current", action="key",
                    value=json.dumps(["ctrl", "a"]),
                    expected_before=r2.data["page_state"], expected_after="screen_changed",
                    operation_id="xvfb-v313-3",
                )
                self.assertTrue(r3.success, r3.error)

                r4 = await core.call(
                    tool="ui.act", target="xvfb:99:current", action="key",
                    value="ctrl+shift+s",
                    expected_before=r3.data["page_state"], expected_after="screen_changed",
                    operation_id="xvfb-v313-4",
                )
                self.assertTrue(r4.success, r4.error)

                st = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(st["actions"], [
                    ["key", "--", "Home"],
                    ["key", "--", "Down"],
                    ["key", "--", "Return"],
                    ["key", "--", "Down"],
                    ["key", "--", "Return"],
                    ["key", "--", "ctrl+a"],
                    ["key", "--", "ctrl+shift+s"],
                ])
            finally:
                ctx.cleanup()

if __name__ == "__main__":
    unittest.main()
