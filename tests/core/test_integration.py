"""Exercise the actual document, data, QA and planner routes without gateway traffic."""
import json
import os
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest.mock import patch

from team_agent.agent import TeamAgent
from team_agent.core.hybrid import TaskProfile, RunState
from team_agent.doc.reader import READER
from tests.data.test_handler import TaskContainerContext
from tests.qa.test_readback import Sandbox
from . import test_agent as fixtures


class OfflineTask:
    def __init__(self, root):
        self.worker = TaskContainerContext(root)
        self.reader = Sandbox(root / "app/output")

    async def exec(self, command, timeout_sec):
        assert timeout_sec > 0
        parts = shlex.split(command)
        if parts[3] == READER:
            return 0, json.dumps({"pages": [[1, "", True]]}), ""
        if parts[1] == "-c":
            return await fixtures.FakeEnvironment().exec(command, timeout_sec)
        if len(parts) == 6:
            return await self.reader.exec(command, timeout_sec * 1000)
        return await self.worker.exec(command, timeout_sec * 1000)


class Integration(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, evidence, expected="42", extra=""):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            root = Path(folder).resolve()
            out = root / "app/output"
            out.mkdir(parents=True)
            gateway = fixtures.AgentTests().d4_gateway()
            gateway.responses[1].choices[0].message.content = json.dumps(
                {"fields": {"total": {"value": 42, "page": 1, "region": "footer"}}})
            verify = gateway.responses[4].choices[0].message.tool_calls[0].function
            args = json.loads(verify.arguments)
            args.update(expected={"header": ["total"], "rows": [[expected]]},
                        observed={"header": ["total"], "rows": [[expected]]}, evidence=[evidence])
            verify.arguments = json.dumps(args)
            agent = TeamAgent.__new__(TeamAgent)
            agent._connection = lambda: gateway
            agent.model_name = "fake-model"
            agent.logs_dir = root
            result = await agent.run("Save total to /app/output/result.csv" + extra, OfflineTask(root), None)
            events = json.loads((root / "trajectory.json").read_text("utf8"))["events"]
            tools = [event["result"] for event in events if event["type"] == "tool"]
            self.assertEqual(len(tools), 4)
            self.assertTrue(all(t["success"] for t in tools), tools)
            self.assertEqual(tools[0]["data"]["values"]["total"], 42)
            self.assertEqual((out / "result.csv").read_text().strip(), "total\n42")
            return result

    async def test_synthetic_invoice_and_fresh_csv(self):
        self.assertEqual(await self.exercise("instruction:Save total"), "PASS")
        self.assertEqual(await self.exercise("instruction:Forged excerpt"), "BLOCKED")
        self.assertEqual(await self.exercise("instruction:Save total", "999"), "BLOCKED")
        self.assertEqual(await self.exercise("instruction:Save total", extra=" and /app/output/other.csv"), "BLOCKED")

    async def test_copy_rechecks_both_files(self):
        from hashlib import sha256
        from team_agent.qa.readback import re_read
        from team_agent.contracts import Verify
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            source = "/app/files/a.pdf"
            output = "/app/output/folder/a.pdf"
            sandbox = TaskContainerContext(root)
            sandbox.copies = {output: source}
            for path in (source, output):
                file = root / path[1:]
                file.parent.mkdir(parents=True)
                file.write_bytes(b"sample")
            args = Verify(tool="qa.verify", artifact=output, observed={}, uncertain=[],
                          evidence=[source], expected={"sha256": sha256(b"sample").hexdigest()})
            self.assertIsNone(await re_read(args, sandbox, 10000))
            self.assertEqual(args.observed, args.expected)
            file.write_bytes(b"changed")
            self.assertIsNone(await re_read(args, sandbox, 10000))
            self.assertNotEqual(args.observed, args.expected)
            (root / source[1:]).write_bytes(b"changed")
            self.assertEqual(await re_read(args, sandbox, 10000), "source digest mismatch")

    def test_profile_scope(self):
        profile = TaskProfile.parse("Use :99. Không ghi ra /app/output/")
        self.assertTrue(profile.forbid_files)
        self.assertNotIn("shop", profile.channels)
        with self.assertRaises(ValueError):
            profile.guard("ui.observe", {"target": "shop:/page"})
        self.assertFalse(RunState(profile).complete())
