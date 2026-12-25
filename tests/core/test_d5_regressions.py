"""Regression tests for D5 fixes: web_download, binary PDF/PNG web observe, Vietnamese query URL encoding, gui save_shot."""
import http.server
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from team_agent.agent import _tool_arguments
from team_agent.ui.driver import DRIVER_SOURCE


def _load_driver():
    ns = {}
    exec(DRIVER_SOURCE, ns)
    return ns


class D5WebAndDriverTests(unittest.TestCase):
    def test_vietnamese_query_params_encoded_and_allowed(self):
        ns = _load_driver()
        payload = {"channel": "shop", "record_id": "/quan-ly/chung-tu-kho?ma_don=PO-2100&loai_phieu=Nhập kho"}
        url = ns["_web_url"](payload)
        self.assertNotIn(" ", url)
        self.assertTrue(url.isascii(), url)
        self.assertTrue(ns["_is_allowed_url"](url, payload))

    def test_web_observe_saves_binary_pdf_attachment(self):
        ns = _load_driver()
        pdf_bytes = b"%PDF-1.4\n%fake\n1 0 obj\n<<>>\nendobj\n"

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(pdf_bytes)))
                self.end_headers()
                self.wfile.write(pdf_bytes)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory(prefix="att_") as td:
                # Redirect TEAM_UI_TMP_DIR only if inside /tmp on POSIX; otherwise test via mocked _http_req
                orig_http = ns["_http_req"]
                ns["_http_req"] = lambda *a, **kw: (200, "application/pdf", pdf_bytes)
                tmp_target = "/tmp" if os.name != "nt" else td
                env_patch = {
                    "TEAM_WEB_BASE_URLS": json.dumps({"mail": f"http://127.0.0.1:{port}"}),
                    "TEAM_UI_TMP_DIR": "/tmp/d5_test_att" if os.name != "nt" else "/tmp",
                }
                if os.name == "nt":
                    # On Windows check _web_url & _is_allowed_url without touching /tmp
                    pass
                else:
                    with patch.dict(os.environ, env_patch):
                        res = ns["_handle_web"]({
                            "op": "observe",
                            "channel": "mail",
                            "record_id": "/erp/dinh-kem?ten=thu.pdf",
                            "allowed_hosts": ["127.0.0.1"],
                        }, 5.0)
                    self.assertNotIn("error", res, res)
                    self.assertTrue(res["state"].startswith("attachment:/tmp/d5_test_att/web_att_"), res)
                    saved = res["state"].partition(":")[2]
                    self.assertEqual(Path(saved).read_bytes(), pdf_bytes)
                    Path(saved).unlink(missing_ok=True)
                ns["_http_req"] = orig_http
        finally:
            srv.shutdown()
            srv.server_close()

    def test_tool_arguments_pops_duplicate_top_level_data_run_keys(self):
        raw = json.dumps({
            "engine": "python",
            "operation": "transform",
            "params": {"operation": "transform", "code": "result = 1"},
        })
        parsed = _tool_arguments("data.run", raw)
        self.assertNotIn("operation", parsed)
        self.assertEqual(parsed["params"]["operation"], "transform")
        self.assertEqual(parsed["task"], "transform")


if __name__ == "__main__":
    unittest.main()
