"""Exercise the real probe and adapter without a network or credentials."""
from contextlib import asynccontextmanager
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from evaluation import gateway_smoke as smoke
from .test_agent import FakeGateway, response


class AddCall(SimpleNamespace):
    def model_dump(self, **kwargs):
        return {"type": "function", "id": self.id, "function": vars(self.function)}


class ChoiceTests(IsolatedAsyncioTestCase):
    async def test_only_f1_forces_function(self):
        call = AddCall(id="call1", function=SimpleNamespace(
            name="add_numbers", arguments='{"a":19,"b":28}'))
        gateway = FakeGateway([
            response("text", content='{"sum":42}'), response("vision", content="123"),
            response("first", calls=[call]), response("second", content="47"),
        ])

        @asynccontextmanager
        async def fake_client(*args):
            yield gateway

        with TemporaryDirectory() as logs, patch.object(smoke, "MODELS", ("fake-model",)), \
                patch.object(smoke, "gateway_client", fake_client), patch("builtins.print"):
            await smoke.probe(None, b"fixture", "123", logs)
        text, vision, first, second = gateway.requests
        self.assertEqual(first.get("tool_choice"),
                         {"type": "function", "function": {"name": "add_numbers"}})
        for request in (text, vision, second):
            self.assertNotIn("tool_choice", request)
        self.assertEqual(second["messages"][-1],
                         {"role": "tool", "tool_call_id": "call1", "content": "47"})
        self.assertEqual(len(first["messages"]), 2)
