"""Synthetic scope and replay regressions."""
import unittest
from unittest.mock import patch
from team_agent.ui import _DRIVER_SOURCE, handle
from team_agent.contracts import Request
from tests.ui.test_ui import FakeUiContext


class ScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_lagging_state_must_not_trigger_replay(self):
        ctx = FakeUiContext()
        for index in range(2):
            request = Request(version="2.1", call_id=str(index), timeout_ms=5000, args={
                "tool": "ui.act", "target": "mail:/message/1", "action": "click",
                "expected_before": "unknown", "expected_after": "sent", "operation_id": str(index)})
            result = await handle(request, ctx)
            self.assertEqual(result.error.code, "UNKNOWN_EFFECT")
        self.assertEqual(len(ctx.dispatches), 1)

    def test_destinations_before_open(self):
        driver = {"__name__": "synthetic"}
        exec(_DRIVER_SOURCE, driver)
        with patch.dict("os.environ", {}, clear=True), patch("os.path.isfile", return_value=False), patch.dict(
                driver, {"_http_req": lambda *a, **kw: (200, "text/html", b"OK")}):
            payload = {"channel": "shop", "op": "observe"}
            for address in ("http://mail.local:8080", "http://10.0.0.2",
                            "http://shop.local:9000", "http://guest@shop.local:8080",
                            "http://shop.local:8080/../.session"):
                with self.subTest(address=address):
                    reply = driver["run"](dict(payload, record_id=address))
                    self.assertEqual(reply.get("error", {}).get("code"), "INVALID_INPUT")
            reply = driver["run"](dict(payload, record_id="/1", op="act",
                                        value='{"path":"//mail.local:8080/reply"}'))
            self.assertEqual(reply.get("error", {}).get("code"), "INVALID_INPUT")

    def test_no_redirect(self):
        driver = {"__name__": "synthetic"}
        exec(_DRIVER_SOURCE, driver)
        self.assertIsNone(driver["_NoRedirect"]().redirect_request(None, None, 302, "", {}, "http://mail.local"))
