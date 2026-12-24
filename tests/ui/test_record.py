"""Observe and mutate must agree on the record, including its query string."""
import json
import unittest
from unittest.mock import Mock, patch

from team_agent.ui.driver import DRIVER_SOURCE


class RecordTests(unittest.TestCase):
    def setUp(self):
        self.driver = {"__name__": "synthetic"}
        exec(DRIVER_SOURCE, self.driver)
        self.http = Mock(return_value=(200, "application/json", b"{}"))
        self.driver["_http_req"] = self.http

    def act(self, path):
        with patch.dict("os.environ", {}, clear=True), patch("os.path.isfile", return_value=False):
            return self.driver["run"]({
                "channel": "shop", "record_id": "/order/101?rev=3", "op": "act",
                "value": json.dumps({"path": path, "json": {"action": "approve"}}),
            })

    def test_other_record_or_unobserved_action_is_never_dispatched(self):
        for path in ("/order/102", "http://shop.local:8080/order/102", "102", "?rev=4",
                     "/order/101/approve", "/order/101", "/order/101?rev=3&id=102"):
            with self.subTest(path=path):
                reply = self.act(path)
                self.http.assert_not_called()
                self.assertEqual(reply["error"]["code"], "INVALID_INPUT")
                self.assertFalse(reply["dispatched"])

    def test_explicit_same_record_and_redirect(self):
        self.http.return_value = (302, "", b"")
        reply = self.act("/order/101?rev=3")
        self.http.assert_called_once()
        self.assertEqual(self.http.call_args.args[0], "http://shop.local:8080/order/101?rev=3")
        self.assertEqual(reply["error"]["code"], "UNKNOWN_EFFECT")
        self.assertTrue(reply["dispatched"])
