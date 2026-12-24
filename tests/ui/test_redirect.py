"""A POST 303 is a request to re-read, never a receipt or a retry."""
import http.server
import json
import threading
import unittest

from team_agent.core import Core
from tests.ui.test_driver import SubprocessDriverContext


class RedirectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.destination = "/mail"
        self.confirm = True
        self.notice = "Sent to b@example.test. Interview 10:00"
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.events.append(("GET", self.path))
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b'<title>Mail</title><form id="reply" action="/mail/send" method="POST">'
                                 b'<input name="in_reply_to" value="M-9" type="hidden">'
                                 b'<textarea name="body"></textarea></form>')
                if outer.confirm and ("POST", "/mail/send") in outer.events:
                    self.wfile.write(("<p>" + outer.notice + "</p>").encode("utf8"))

            def do_POST(self):
                outer.events.append(("POST", self.path))
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(303)
                self.send_header("Location", outer.destination)
                self.end_headers()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = "http://127.0.0.1:" + str(server.server_port)
        ctx = SubprocessDriverContext(
            env_overrides={"TEAM_WEB_BASE_URLS": json.dumps({"mail": base}),
                           "TEAM_SESSION_FILE": "missing-synthetic-session"},
            allowed_channels={"mail"}, allowed_hosts={"127.0.0.1"})
        self.addCleanup(ctx.cleanup)
        self.core = Core(ctx)

    async def send(self, op="post", action="click", reply="M-9", target="mail:/mail#reply"):
        return await self.core.call(tool="ui.act", target=target, action=action, operation_id=op,
                                    expected_before="Mail", expected_after="Interview 10:00",
                                    value=json.dumps({"path": "/mail/send", "data": {
                                        "in_reply_to": reply, "to": "b@example.test", "subject": "Invitation",
                                        "body": "Interview 10:00"}}))

    async def test_confirm_and_dedupe(self):
        result = await self.send()
        self.assertTrue(result.success, result.error)
        self.assertEqual(self.events, [("GET", "/mail"), ("POST", "/mail/send"), ("GET", "/mail")])
        self.assertIn("303", str(result.evidence))
        duplicate = await self.send(op="retry", target="mail:/mail")
        self.assertFalse(duplicate.success)
        self.assertEqual(self.events.count(("POST", "/mail/send")), 1)

    async def test_wait_is_not_post(self):
        self.assertFalse((await self.send(action="wait")).success)
        self.assertNotIn(("POST", "/mail/send"), self.events)

    async def test_new_positive_notice_from_same_origin(self):
        self.destination = "/mail?sent=1"
        self.notice = "Đã gửi thư."
        result = await self.send()
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.data["state"], self.notice)
        self.assertEqual(self.events[-1], ("GET", self.destination))

    async def test_unrelated_record_is_not_a_receipt(self):
        self.destination = "/mail/send"
        result = await self.send()
        self.assertEqual(result.error.code, "UNKNOWN_EFFECT")
        self.assertEqual(self.events[-1], ("POST", "/mail/send"))

    async def test_no_confirmation(self):
        self.confirm = False
        result = await self.send()
        self.assertEqual(result.error.code, "UNKNOWN_EFFECT")
        self.assertEqual(self.events[-1], ("GET", "/mail"))
        self.assertTrue(self.core.blocked)

    async def test_unsafe_location(self):
        self.destination = "http://127.0.0.1:1/bad"
        result = await self.send()
        self.assertEqual(result.error.code, "UNKNOWN_EFFECT")
        self.assertEqual(self.events[-1], ("POST", "/mail/send"))

    async def test_changed_hidden_reference(self):
        result = await self.send(reply="M-8")
        self.assertFalse(result.success)
        self.assertNotIn(("POST", "/mail/send"), self.events)

    async def test_sent_table_row_confirms_reply(self):
        self.notice = "</td><td>b@example.test</td><td>Invitation</td><td>M-9</td>"
        result = await self.core.call(tool="ui.act", target="mail:/mail#reply", action="click",
                                      operation_id="sent-table", expected_before="Mail", expected_after="Đã gửi",
                                      value=json.dumps({"path": "/mail/send", "data": {
                                          "in_reply_to": "M-9", "to": "b@example.test",
                                          "subject": "Invitation", "body": "Interview 10:00"}}))
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.data["state"], "Invitation")
