import asyncio
import base64
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, patch

from team_agent.agent import TeamAgent, _tool_arguments, run_task
from team_agent.contracts import Failure, Result
from team_agent.core import Core
from team_agent.core.budget import QuotaExceeded, TokenBudget


def response(response_id, *, content=None, calls=(), tokens=10):
    return SimpleNamespace(
        id=response_id,
        model="fake-model",
        usage=SimpleNamespace(total_tokens=tokens),
        choices=[SimpleNamespace(
            finish_reason="tool_calls" if calls else "stop",
            message=SimpleNamespace(content=content, tool_calls=list(calls)),
        )],
    )


def call(call_id, name, arguments):
    return SimpleNamespace(
        id=call_id, type="function",
        function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
    )


class FakeGateway:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        value = self.responses.pop(0)
        if isinstance(value, BaseException):
            raise value
        return value


class FakeEnvironment:
    async def exec(self, command, timeout_sec):
        self.command = command
        image = b"\x89PNG\r\n\x1a\nsynthetic"
        return 0, json.dumps({
            "mime": "image/png",
            "data": base64.b64encode(image).decode("ascii"),
        }), ""


def make_routes(written):
    async def document(req, ctx):
        text = await ctx.infer("Read total", [req.args.path], req.timeout_ms)
        return Result(version=req.version, call_id=req.call_id, success=True,
                      data={"values": json.loads(text), "uncertain": []},
                      evidence=["synthetic image extraction"], error=None)

    async def process(req, ctx):
        return Result(version=req.version, call_id=req.call_id, success=True,
                      data={"result": {"total": sum(req.args.params["items"])}},
                      evidence=["deterministic sum"], error=None)

    async def write(req, ctx):
        written.append(req.args.path)
        return Result(version=req.version, call_id=req.call_id, success=True,
                      data={"path": req.args.path, "verified": True},
                      evidence=["readback"], error=None)

    async def verify(req, ctx):
        equal = req.args.expected == req.args.observed
        return Result(version=req.version, call_id=req.call_id, success=True,
                      data={"verdict": "PASS" if equal else "REPAIR",
                            "issues": [] if equal else ["mismatch"]},
                      evidence=["comparison"], error=None)
    return {"doc": document, "data": route_data(process, write), "qa": verify}


class AgentTests(unittest.IsolatedAsyncioTestCase):
    def make_agent(self, model, logs_dir, routes):
        agent = TeamAgent.__new__(TeamAgent)
        agent._connection = lambda: model
        agent.model_name = "fake-model"
        agent.logs_dir = logs_dir
        agent._new_core = lambda adapter, trajectory: Core(
            adapter, routes, trajectory=trajectory,
        )
        return agent

    def d4_gateway(self, suffix=""):
        return FakeGateway([
            response(f"{suffix}r1", calls=[call("tc-doc", "doc_extract", {
                "path": "/app/files/invoice.png", "fields": ["total"],
            })]),
            response(f"{suffix}vision", content='{"total":42}'),
            response(f"{suffix}r2", calls=[call("tc-sum", "data_run", {
                "engine": "python", "task": "sum", "inputs": [],
                "params": {"items": [42]},
            })]),
            response(f"{suffix}r3", calls=[call("tc-write", "data_write", {
                "path": "/app/output/result.csv",
                "content": {"header": ["total"], "rows": [[42]]},
            })]),
            response(f"{suffix}r4", calls=[call("tc-qa", "qa_verify", {
                "artifact": "/app/output/result.csv",
                "expected": {"total": 42}, "observed": {"total": 42},
                "evidence": ["fresh file readback"], "uncertain": [],
            })]),
            response(f"{suffix}r5", content="Done"),
        ])

    async def test_team_agent_runs_d4_and_writes_trajectory(self):
        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            gateway = self.d4_gateway()
            written = []
            agent = self.make_agent(gateway, logs, make_routes(written))
            environment = FakeEnvironment()
            result = await agent.run(
                "Extract invoice total and save CSV.", environment, SimpleNamespace(logs_dir=logs),
            )

            self.assertEqual(result, "PASS")
            self.assertEqual(written, ["/app/output/result.csv"])
            self.assertFalse(gateway.requests[0]["stream"])
            self.assertEqual(gateway.requests[0]["model"], "fake-model")
            self.assertIn({"role": "tool", "tool_call_id": "tc-doc", "content": ANY},
                          gateway.requests[2]["messages"])
            image_url = gateway.requests[1]["messages"][1]["content"][1]["image_url"]["url"]
            self.assertTrue(image_url.startswith("data:image/png;base64,"))
            self.assertTrue(environment.command.startswith("python3 -c "))
            trajectory = json.loads((Path(logs) / "trajectory.json").read_text(encoding="utf-8"))
            self.assertEqual(trajectory["version"], "2.1")
            self.assertEqual(sum(item["type"] == "model" for item in trajectory["events"]), 6)
            recorded_image = trajectory["events"][1]["messages"][1]["content"][1]["image_url"]["url"]
            self.assertEqual(recorded_image, "[IMAGE DATA OMITTED]")

    async def test_two_runs_have_separate_history_and_trajectory(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            jobs = []
            for suffix in ("a", "b"):
                logs = Path(root) / suffix
                logs.mkdir()
                written = []
                agent = self.make_agent(self.d4_gateway(suffix), logs, make_routes(written))
                jobs.append(agent.run(suffix, FakeEnvironment(), SimpleNamespace()))
            outcomes = await asyncio.gather(*jobs)
            self.assertEqual(outcomes, ["PASS", "PASS"])
            for name in ("a", "b"):
                record = json.loads((Path(root) / name / "trajectory.json").read_text(encoding="utf-8"))
                ids = [event["response_id"] for event in record["events"] if event["type"] == "model"]
                self.assertTrue(ids[0].startswith(name))
                self.assertEqual(len(set(event["sequence"] for event in record["events"])),
                                 len(record["events"]))

    async def test_unknown_tool_effect_blocks_later_writes(self):
        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            gateway = FakeGateway([
                response("r1", calls=[call("tc-run", "data_run", {
                    "engine": "python", "task": "change", "inputs": [],
                    "params": {"items": [1]},
                })]),
                response("r2", calls=[call("tc-write", "data_write", {
                    "path": "/app/output/no.csv", "content": {"header": ["x"], "rows": []},
                })]),
                response("r3", content="I cannot confirm completion."),
            ])
            writes = []

            async def fail(req, ctx):
                raise RuntimeError("lost tool reply")

            async def write(req, ctx):
                writes.append(req.args.path)
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"path": req.args.path, "verified": True},
                              evidence=["readback"], error=None)

            agent = self.make_agent(gateway, logs, {"data": route_data(fail, write)})
            status = await agent.run("Do a change.", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(status, "BLOCKED")
            self.assertEqual(writes, [])
            record = json.loads((Path(logs) / "trajectory.json").read_text(encoding="utf-8"))
            self.assertIn("UNKNOWN_EFFECT", json.dumps(record))

    async def test_model_timeout_is_recorded_and_stops(self):
        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            agent = self.make_agent(FakeGateway([TimeoutError("gateway timed out")]), logs, {})
            status = await agent.run("Test.", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(status, "BLOCKED")
            record = json.loads((Path(logs) / "trajectory.json").read_text(encoding="utf-8"))
            self.assertTrue(any(item["type"] == "model_error" for item in record["events"]))
            self.assertEqual(record["events"][-1]["status"], "BLOCKED")

    async def test_run_task_helper_and_token_quota(self):
        async def plan(core, issues):
            return {"artifact": "x", "expected": {"n": 1}, "observed": {"n": 1},
                    "evidence": ["fresh"], "uncertain": []}

        async def qa(req, ctx):
            return Result(version=req.version, call_id=req.call_id, success=True,
                          data={"verdict": "PASS", "issues": []},
                          evidence=["comparison"], error=None)

        self.assertEqual(await run_task(None, plan, {"qa": qa}), "PASS")
        budget = TokenBudget(limit=10, context_limit=10)
        with self.assertRaises(QuotaExceeded):
            budget.reserve([{"role": "user", "content": "x" * 100}], 8)

    async def test_round2_bare_models_selects_vpro_and_uses_modular_prompt(self):
        with tempfile.TemporaryDirectory() as logs, patch.dict(
            os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}
        ):
            gateway = FakeGateway([response("r1", content="Done")])
            agent = self.make_agent(gateway, logs, {})
            agent.model_name = "v-flash"
            await agent.run("Đọc /app/files/a.csv và ghi /app/output/answer.json", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(gateway.requests[0]["model"], "v-pro")
            sys_prompt = gateway.requests[0]["messages"][0]["content"]
            self.assertNotIn("Tkinter", sys_prompt)
            self.assertNotIn("response_forms", sys_prompt)

    async def test_round2_budget_and_deadline_env_defaults(self):
        seen_budget = []
        seen_deadline = []
        with tempfile.TemporaryDirectory() as logs, patch.dict(
            os.environ, {"VNPTAI_MODELS": "v-pro"}
        ):
            os.environ.pop("TEAM_TOKEN_LIMIT", None)
            os.environ.pop("TEAM_DEADLINE_SEC", None)
            gateway = FakeGateway([response("r1", content="Done")])
            agent = self.make_agent(gateway, logs, {})
            orig_loop = agent._loop

            async def spy_loop(instruction, adapter, trajectory, started, budget):
                seen_budget.append(budget.limit)
                seen_deadline.append(adapter.deadline - started)
                return await orig_loop(instruction, adapter, trajectory, started, budget)

            agent._loop = spy_loop
            await agent.run("Test.", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(seen_budget, [1_500_000])
            self.assertAlmostEqual(seen_deadline[0], 565, delta=1.0)

    async def test_length_finish_reason_boosts_next_turn_max_tokens_to_8192(self):
        truncated = SimpleNamespace(
            id="r1", model="fake-model", usage=SimpleNamespace(total_tokens=10),
            choices=[SimpleNamespace(finish_reason="length", message=SimpleNamespace(content="", tool_calls=[]))],
        )
        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            gateway = FakeGateway([truncated, response("r2", content="Done")])
            agent = self.make_agent(gateway, logs, {})
            await agent.run("Test.", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(gateway.requests[1]["max_tokens"], 8192)

    async def test_bad_request_force_compacts_and_retries_once_then_blocks_cleanly(self):
        class BadRequestError(Exception):
            status_code = 400

        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            gateway = FakeGateway([
                BadRequestError("context too long"),
                response("r2", content="Done after compact"),
            ])
            agent = self.make_agent(gateway, logs, {})
            # Provide dummy run; first BadRequestError triggers force-compact retry once.
            status = await agent.run("Test.", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(len(gateway.requests), 2)
            self.assertEqual(status, "BLOCKED")  # no output written -> BLOCKED cleanly

        with tempfile.TemporaryDirectory() as logs2, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            gateway2 = FakeGateway([
                BadRequestError("too long"),
                BadRequestError("still too long"),
            ])
            agent2 = self.make_agent(gateway2, logs2, {})
            status2 = await agent2.run("Test.", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(status2, "BLOCKED")
            record = json.loads((Path(logs2) / "trajectory.json").read_text("utf-8"))
            self.assertEqual(record["events"][-1]["status"], "BLOCKED")

    async def test_api_error_and_core_call_quota_exceeded_do_not_crash(self):
        class APITimeoutError(Exception):
            pass

        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}),                 patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            agent = self.make_agent(FakeGateway([APITimeoutError("timeout")] * 6), logs, {})
            status = await agent.run("Test.", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(status, "BLOCKED")

        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            async def quota_doc(req, ctx):
                raise QuotaExceeded("ocr quota exhausted")

            gateway = FakeGateway([
                response("r1", calls=[call("tc-doc", "doc_extract", {
                    "path": "/app/files/invoice.png", "fields": ["total"],
                })]),
            ])
            agent = self.make_agent(gateway, logs, {"doc": quota_doc})
            status = await agent.run("Extract invoice.", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(status, "BLOCKED")

    async def test_local_64k_quota_exceeded_retries_once_but_exhausted_quota_stops(self):
        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            gateway = FakeGateway([
                QuotaExceeded("task context or token quota exhausted"),
                response("r2", content="Recovered after force compact"),
            ])
            agent = self.make_agent(gateway, logs, {})
            status = await agent.run("Test.", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(status, "BLOCKED")
            self.assertEqual(len(gateway.requests), 2)
            record = json.loads((Path(logs) / "trajectory.json").read_text("utf-8"))
            self.assertTrue(any(e.get("error") == "force_compact_retry" for e in record["events"]))

        with tempfile.TemporaryDirectory() as logs2, patch.dict(
            os.environ, {"VNPTAI_MODELS": "fake-model", "TEAM_TOKEN_LIMIT": "10000"}
        ):
            gateway2 = FakeGateway([
                QuotaExceeded("task context or token quota exhausted"),
                response("r-should-not-run", content="Should not retry"),
            ])
            agent2 = self.make_agent(gateway2, logs2, {})
            status2 = await agent2.run("Test.", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(status2, "BLOCKED")
            self.assertEqual(len(gateway2.requests), 1)

    async def test_single_qa_citation_block_nudges_once_instead_of_stopping(self):
        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            gateway = FakeGateway([
                response("r1", calls=[call("tc-write", "data_write", {
                    "path": "/app/output/answer.json", "content": {"ok": True},
                })]),
                response("r2", calls=[call("tc-qa1", "qa_verify", {
                    "artifact": "/app/output/answer.json",
                    "expected": {"ok": True}, "observed": {"ok": True},
                    "evidence": ["instruction:paraphrased bad excerpt"], "uncertain": [],
                })]),
                response("r3", content="Done summary"),
                response("r4", calls=[call("tc-qa2", "qa_verify", {
                    "artifact": "/app/output/answer.json",
                    "expected": {"ok": True}, "observed": {"ok": True},
                    "evidence": ["instruction:Write exact answer.json"], "uncertain": [],
                })]),
                response("r5", content="Completed cleanly"),
            ])
            verdicts = iter(["BLOCKED", "PASS"])

            async def write(req, ctx):
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"path": req.args.path, "verified": True},
                              evidence=["readback"], error=None)

            async def qa(req, ctx):
                v = next(verdicts)
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"verdict": v, "issues": [] if v == "PASS" else ["uncertain: unverified instruction excerpt"]},
                              evidence=["check"], error=None)

            agent = self.make_agent(gateway, logs, {"data": route_data(write, write), "qa": qa})
            status = await agent.run("Write exact answer.json to /app/output/answer.json", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(status, "PASS")
            self.assertEqual(len(gateway.requests), 5)
            self.assertTrue(any("literal substring" in str(m.get("content", "")) for m in gateway.requests[3]["messages"]))

    def test_qa_verify_strips_common_type_prefixes_before_app_path(self):
        for pfx in ("file:", "json:", "csv:", "txt:", "xlsx:", "JSON:"):
            args = _tool_arguments("qa.verify", json.dumps({
                "artifact": f"{pfx}/app/output/answer.json",
                "expected": {"ok": True},
            }))
            self.assertEqual(args["artifact"], "/app/output/answer.json")
        # Non-/app prefix stays untouched so guard can reject it.
        ui_args = _tool_arguments("qa.verify", json.dumps({
            "artifact": "ui:shop:/admin/don-mua/DMH-1",
            "expected": {"state": "x"},
        }))
        self.assertEqual(ui_args["artifact"], "ui:shop:/admin/don-mua/DMH-1")

    async def test_non_mutating_ui_act_failure_preserves_last_verdict_pass(self):
        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            gateway = FakeGateway([
                response("r1", calls=[call("tc-obs", "ui_observe", {"target": "shop:/admin"})]),
                response("r2", calls=[call("tc-act1", "ui_act", {
                    "target": "shop:/admin", "action": "click", "value": "",
                    "expected_before": "before", "expected_after": "after",
                    "operation_id": "op1",
                })]),
                response("r3", calls=[call("tc-write", "data_write", {
                    "path": "/app/output/answer.json", "content": {"ok": True},
                })]),
                response("r4", calls=[call("tc-qaui", "qa_verify", {
                    "artifact": "ui:shop:/admin", "expected": {"state": "after"},
                    "observed": {"state": "after"}, "evidence": ["instruction:Write exact answer.json"], "uncertain": [],
                })]),
                response("r5", calls=[call("tc-qa", "qa_verify", {
                    "artifact": "/app/output/answer.json", "expected": {"ok": True},
                    "observed": {"ok": True}, "evidence": ["instruction:Write exact answer.json"], "uncertain": [],
                })]),
                response("r6", calls=[call("tc-act2", "ui_act", {
                    "target": "shop:/admin", "action": "click", "value": "",
                    "expected_before": "stale", "expected_after": "after2",
                    "operation_id": "op2",
                })]),
                response("r7", content="All done"),
            ])
            acts = iter([
                Result(version="2.1", call_id="c2", success=True, data={"verified": True, "state": "after", "operation_id": "op1"}, evidence=["e"], error=None),
                Result(version="2.1", call_id="c6", success=False, data={}, evidence=[],
                       error=Failure(code="STATE_CHANGED", message="stale", retryable=False)),
            ])

            async def ui(req, ctx):
                if req.args.tool == "ui.observe":
                    return Result(version=req.version, call_id=req.call_id, success=True,
                                  data={"state": "before", "elements": []}, evidence=["e"], error=None)
                r = next(acts)
                return r.model_copy(update={"call_id": req.call_id})

            async def write(req, ctx):
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"path": req.args.path, "verified": True}, evidence=["readback"], error=None)

            async def qa(req, ctx):
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"verdict": "PASS", "issues": []}, evidence=["check"], error=None)

            agent = self.make_agent(gateway, logs, {"ui": ui, "data": route_data(write, write), "qa": qa})
            status = await agent.run("Trên http://shop.local/admin, cập nhật đơn và ghi /app/output/answer.json", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(status, "PASS")
            tr = json.loads((Path(logs) / "trajectory.json").read_text("utf-8"))
            err_codes = [(e["result"].get("error") or {}).get("code") for e in tr["events"] if e["type"] == "tool" and not e["result"]["success"]]
            self.assertEqual(err_codes, ["STATE_CHANGED"])

    async def test_unknown_effect_ui_act_clears_last_verdict(self):
        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            gateway = FakeGateway([
                response("r1", calls=[call("tc-obs", "ui_observe", {"target": "shop:/admin"})]),
                response("r2", calls=[call("tc-write", "data_write", {
                    "path": "/app/output/answer.json", "content": {"ok": True},
                })]),
                response("r3", calls=[call("tc-qa", "qa_verify", {
                    "artifact": "/app/output/answer.json", "expected": {"ok": True},
                    "observed": {"ok": True}, "evidence": ["instruction:Write exact answer.json"], "uncertain": [],
                })]),
                response("r4", calls=[call("tc-act", "ui_act", {
                    "target": "shop:/admin", "action": "click", "value": "",
                    "expected_before": "before", "expected_after": "after",
                    "operation_id": "op-unk",
                })]),
                response("r5", content="Claim done"),
            ])

            async def ui(req, ctx):
                if req.args.tool == "ui.observe":
                    return Result(version=req.version, call_id=req.call_id, success=True,
                                  data={"state": "before", "elements": []}, evidence=["e"], error=None)
                return Result(version=req.version, call_id=req.call_id, success=False, data={}, evidence=[],
                              error=Failure(code="UNKNOWN_EFFECT", message="timeout", retryable=False))

            async def write(req, ctx):
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"path": req.args.path, "verified": True}, evidence=["readback"], error=None)

            async def qa(req, ctx):
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"verdict": "PASS", "issues": []}, evidence=["check"], error=None)

            agent = self.make_agent(gateway, logs, {"ui": ui, "data": route_data(write, write), "qa": qa})
            status = await agent.run("Trên http://shop.local/admin, cập nhật đơn và ghi /app/output/answer.json", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(status, "BLOCKED")
            tr = json.loads((Path(logs) / "trajectory.json").read_text("utf-8"))
            err_codes = [(e["result"].get("error") or {}).get("code") for e in tr["events"] if e["type"] == "tool" and not e["result"]["success"]]
            self.assertEqual(err_codes, ["UNKNOWN_EFFECT"])

    def test_ui_act_infers_gui_local_target_from_expected_before(self):
        args = _tool_arguments("ui.act", json.dumps({
            "action": "click", "value": "100,200",
            "expected_before": "gui.local|screen:abc123", "expected_after": "gui.local|screen:abc123",
            "operation_id": "op1",
        }))
        self.assertEqual(args["target"], "gui.local:desktop")
        self.assertEqual(args["expected_after"], "screen_changed")

    async def test_xlsx_rewrite_ignores_self_output_in_adapter_sources(self):
        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            gateway = FakeGateway([
                response("r1", calls=[call("tc-w1", "data_write", {
                    "path": "/app/output/bang_ke.xlsx",
                    "content": {"header": ["A", "B"], "rows": [["x", 1]]},
                })]),
                response("r2", calls=[call("tc-run", "data_run", {
                    "engine": "python", "task": "check",
                    "inputs": ["/app/output/bang_ke.xlsx"],
                    "params": {"operation": "transform", "code": "result = {'ok': True}"},
                })]),
                response("r3", calls=[call("tc-w2", "data_write", {
                    "path": "/app/output/bang_ke.xlsx",
                    "content": {"sheets": [{"name": "Tong hop", "rows": [["A", "B"], ["x", 2]]}]},
                })]),
                response("r4", calls=[call("tc-qa", "qa_verify", {
                    "artifact": "/app/output/bang_ke.xlsx",
                    "expected": {"sheets": {"Tong hop": [["A", "B"], ["x", 2]]}},
                    "observed": {"sheets": {"Tong hop": [["A", "B"], ["x", 2]]}},
                    "evidence": ["instruction:Ghi /app/output/bang_ke.xlsx"], "uncertain": [],
                })]),
                response("r5", content="Done"),
            ])
            writes = []

            async def data_fn(req, ctx):
                if req.args.tool == "data.write":
                    writes.append(req.args.path)
                    return Result(version=req.version, call_id=req.call_id, success=True,
                                  data={"path": req.args.path, "verified": True}, evidence=["readback"], error=None)
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"result": {"ok": True}}, evidence=["run"], error=None)

            async def qa_fn(req, ctx):
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"verdict": "PASS", "issues": []}, evidence=["check"], error=None)

            agent = self.make_agent(gateway, logs, {"data": data_fn, "qa": qa_fn})
            status = await agent.run("Ghi /app/output/bang_ke.xlsx", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(status, "PASS")
            self.assertEqual(writes, ["/app/output/bang_ke.xlsx", "/app/output/bang_ke.xlsx"])



    async def test_default_text_max_tokens_is_8192_and_vision_is_3072_boosted_on_length(self):
        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro"}):
            gateway = FakeGateway([response("r1", content="Done")])
            agent = self.make_agent(gateway, logs, {})
            await agent.run("Test text max tokens.", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(gateway.requests[0]["max_tokens"], 8192)

        truncated_vis = SimpleNamespace(
            id="rv2", model="v-pro", usage=SimpleNamespace(total_tokens=10),
            choices=[SimpleNamespace(finish_reason="length", message=SimpleNamespace(content="", tool_calls=[]))],
        )
        with tempfile.TemporaryDirectory() as logs2, patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro"}):
            gateway2 = FakeGateway([
                response("rv1", calls=[call("tc-obs", "ui_observe", {"target": "gui.local:desktop"})]),
                truncated_vis,
                *[response(f"rv{i}", content="Done") for i in range(3, 12)],
            ])
            async def ui_obs(req, ctx):
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"state": "gui.local|screen:1", "elements": [], "screenshot_path": "/tmp/s.png"},
                              evidence=["e"], error=None)
            agent2 = self.make_agent(gateway2, logs2, {"ui": ui_obs})
            await agent2.run("Trên gui.local duyệt đơn; không cần ghi /app/output/", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(gateway2.requests[0]["max_tokens"], 8192)
            self.assertEqual(gateway2.requests[1]["max_tokens"], 3072)
            self.assertEqual(gateway2.requests[2]["max_tokens"], 8192)


    async def test_completion_nudge_deduplicates_multi_page_ui_targets_per_channel(self):
        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            gateway = FakeGateway([
                response("r1", calls=[call("tc-o1", "ui_observe", {"target": "shop:/p1"})]),
                response("r2", calls=[call("tc-o2", "ui_observe", {"target": "shop:/p2"})]),
                response("r3", calls=[call("tc-a1", "ui_act", {
                    "target": "shop:/p1", "action": "click", "value": "",
                    "expected_before": "s1", "expected_after": "s1b", "operation_id": "op1",
                })]),
                response("r4", calls=[call("tc-a2", "ui_act", {
                    "target": "shop:/p2", "action": "click", "value": "",
                    "expected_before": "s2", "expected_after": "s2b", "operation_id": "op2",
                })]),
                response("r5", calls=[call("tc-w", "data_write", {
                    "path": "/app/output/answer.json", "content": {"ok": True},
                })]),
                response("r6", calls=[call("tc-qa1", "qa_verify", {
                    "artifact": "/app/output/answer.json", "expected": {"ok": True},
                    "observed": {"ok": True}, "evidence": ["instruction:cap nhat"], "uncertain": [],
                })]),
                response("r7", content="Done early"),
                response("r8", calls=[call("tc-qa2", "qa_verify", {
                    "artifact": "ui:shop:/p1", "expected": {"state": "s1b"},
                    "observed": {"state": "s1b"}, "evidence": ["instruction:cap nhat"], "uncertain": [],
                })]),
                response("r9", content="All done"),
            ])
            async def ui_fn(req, ctx):
                if req.args.tool == "ui.observe":
                    st = "s1" if req.args.target.endswith("/p1") else "s2"
                    return Result(version=req.version, call_id=req.call_id, success=True,
                                  data={"state": st, "elements": []}, evidence=["e"], error=None)
                st = "s1b" if req.args.target.endswith("/p1") else "s2b"
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"verified": True, "state": st, "operation_id": req.args.operation_id},
                              evidence=["e"], error=None)
            async def write_fn(req, ctx):
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"path": req.args.path, "verified": True}, evidence=["r"], error=None)
            async def qa_fn(req, ctx):
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"verdict": "PASS", "issues": []}, evidence=["q"], error=None)
            agent = self.make_agent(gateway, logs, {"ui": ui_fn, "data": route_data(write_fn, write_fn), "qa": qa_fn})
            status = await agent.run("Tren http://shop.local/p1 cap nhat gia va ghi /app/output/answer.json", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(status, "PASS")
            # Nudge message before r8 must list only ONE ui:shop:* target, not both!
            nudge_msg = next(m["content"] for m in gateway.requests[7]["messages"] if "Unverified targets:" in str(m.get("content", "")))
            self.assertEqual(nudge_msg.count("ui:shop:"), 1)
            self.assertIn("ui:shop:/p1", nudge_msg)
            self.assertNotIn("ui:shop:/p2", nudge_msg)

def route_data(process, write):
    async def handler(req, ctx):
        return await (process if req.args.tool == "data.run" else write)(req, ctx)
    return handler


    async def test_citation_only_qa_blocked_still_nudges_with_concrete_evidence(self):
        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            gateway = FakeGateway([
                response("r1", calls=[call("tc-o1", "ui_observe", {"target": "shop:/"})]),
                response("r2", calls=[call("tc-a1", "ui_act", {
                    "target": "shop:/", "action": "type", "value": '{"path":"/api/v1/x","method":"POST","json":{}}',
                    "expected_before": "s0", "expected_after": "screen_changed", "operation_id": "op1",
                })]),
                response("r3", calls=[call("tc-w", "data_write", {
                    "path": "/app/output/answer.json", "content": {"ok": True},
                })]),
                # First qa_verify on ui:shop:/ fails ONLY on citation format
                response("r4", calls=[call("tc-qa-ui-bad", "qa_verify", {
                    "artifact": "ui:shop:/", "mode": "subset", "expected": {"state": "s0"},
                    "observed": {}, "evidence": ["/app/output/answer.json"], "uncertain": [],
                })]),
                # Answer passes qa_verify, then model tries to stop without re-verifying ui:shop:/
                response("r5", calls=[call("tc-qa-ans", "qa_verify", {
                    "artifact": "/app/output/answer.json", "expected": {"ok": True},
                    "observed": {"ok": True}, "evidence": ["instruction:Cap nhat gia ban tren shop"], "uncertain": [],
                })]),
                response("r6", content="Done early"),
                # Nudge must fire and provide concrete instruction:... evidence, leading to PASS!
                response("r7", calls=[call("tc-qa-ui-ok", "qa_verify", {
                    "artifact": "ui:shop:/", "mode": "subset", "expected": {"state": "s0"},
                    "observed": {"state": "s0"}, "evidence": ["instruction:Cap nhat gia ban tren shop"], "uncertain": [],
                })]),
                response("r8", content="All verified"),
            ])
            async def ui_fn(req, ctx):
                if req.args.tool == "ui.observe":
                    return Result(version=req.version, call_id=req.call_id, success=True,
                                  data={"state": "s0", "elements": []}, evidence=["e"], error=None)
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"verified": True, "state": "screen_changed", "operation_id": req.args.operation_id},
                              evidence=["e"], error=None)
            async def write_fn(req, ctx):
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"path": req.args.path, "verified": True}, evidence=["w"], error=None)
            async def qa_fn(req, ctx):
                if req.args.evidence == ["/app/output/answer.json"]:
                    return Result(version=req.version, call_id=req.call_id, success=True,
                                  data={"verdict": "BLOCKED", "issues": ["uncertain: expected has no independent source"]},
                                  evidence=req.args.evidence, error=None)
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"verdict": "PASS", "issues": []}, evidence=req.args.evidence, error=None)
            agent = self.make_agent(gateway, logs, {"ui": ui_fn, "data": route_data(write_fn, write_fn), "qa": qa_fn})
            status = await agent.run(
                "Cap nhat gia ban tren http://shop.local:8080/ va ghi /app/output/answer.json",
                FakeEnvironment(), SimpleNamespace(),
            )
            self.assertEqual(status, "PASS")
            nudge_msgs = [m["content"] for m in gateway.requests[6]["messages"] if m.get("role") == "user"]
            self.assertTrue(any("instruction:Cap nhat gia ban" in str(c) for c in nudge_msgs))

    async def test_ui_act_schema_requires_value_and_qa_pass_emits_stop_hint(self):
        from team_agent.agent import _OPENAI_TOOLS
        ui_act_schema = next(t["function"]["parameters"] for t in _OPENAI_TOOLS if t["function"]["name"] == "ui_act")
        self.assertIn("value", ui_act_schema["required"])
        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            gateway = FakeGateway([
                response("r1", calls=[call("tc-w", "data_write", {
                    "path": "/app/output/answer.json", "content": {"ok": True},
                })]),
                response("r2", calls=[call("tc-qa", "qa_verify", {
                    "artifact": "/app/output/answer.json", "expected": {"ok": True},
                    "observed": {"ok": True}, "evidence": ["instruction:Write /app/output/answer.json"], "uncertain": [],
                })]),
                response("r3", content="Done"),
            ])
            async def write_fn(req, ctx):
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"path": req.args.path, "verified": True}, evidence=["w"], error=None)
            async def qa_fn(req, ctx):
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"verdict": "PASS", "issues": []}, evidence=req.args.evidence, error=None)
            agent = self.make_agent(gateway, logs, {"data": route_data(write_fn, write_fn), "qa": qa_fn})
            status = await agent.run("Write /app/output/answer.json", FakeEnvironment(), SimpleNamespace())
            self.assertEqual(status, "PASS")
            last_tool_msg = [m for m in gateway.requests[2]["messages"] if m.get("role") == "tool"][-1]
            self.assertIn("ALL_REQUIRED_TARGETS_VERIFIED", last_tool_msg["content"])

    async def test_data_inspect_on_output_does_not_pollute_sources_and_qa_tolerance_none_sanitized(self):
        args = _tool_arguments("qa.verify", json.dumps({
            "artifact": "/app/output/answer.json", "expected": {"a": 1}, "observed": {},
            "evidence": ["instruction:test prompt line here"], "uncertain": [], "tolerance": None,
        }))
        self.assertNotIn("tolerance", args)
        with tempfile.TemporaryDirectory() as logs, patch.dict(os.environ, {"VNPTAI_MODELS": "fake-model"}):
            gateway = FakeGateway([
                response("r1", calls=[call("tc-o1", "ui_observe", {"target": "gui.local:desktop"})]),
                response("r2", calls=[call("tc-a1", "ui_act", {
                    "target": "gui.local:desktop", "action": "click", "value": "10,20",
                    "expected_before": "gui.local|screen:1", "expected_after": "screen_changed", "operation_id": "op1",
                })]),
                response("r3", calls=[call("tc-w", "data_write", {
                    "path": "/app/output/answer.json", "content": {"ok": True},
                })]),
                response("r4", calls=[call("tc-ins", "data_inspect", {"path": "/app/output/answer.json"})]),
                response("r5", calls=[call("tc-qa1", "qa_verify", {
                    "artifact": "/app/output/answer.json", "expected": {"ok": True},
                    "observed": {}, "evidence": ["instruction:bad"], "uncertain": [],
                })]),
                response("r6", calls=[call("tc-qa2", "qa_verify", {
                    "artifact": "ui:gui.local:desktop", "mode": "subset", "expected": {"state": "gui.local|screen:2"},
                    "observed": {"state": "gui.local|screen:2"}, "evidence": ["instruction:Xu ly phieu chi gui.local"], "uncertain": [],
                })]),
                response("r7", content="Done"),
                response("r8", calls=[call("tc-qa3", "qa_verify", {
                    "artifact": "/app/output/answer.json", "expected": {"ok": True},
                    "observed": {"ok": True}, "evidence": ["instruction:Xu ly phieu chi gui.local"], "uncertain": [],
                })]),
                response("r9", content="All done"),
            ])
            async def ui_fn(req, ctx):
                if req.args.tool == "ui.observe":
                    return Result(version=req.version, call_id=req.call_id, success=True,
                                  data={"state": "gui.local|screen:1", "elements": []}, evidence=["e"], error=None)
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"verified": True, "state": "screen_changed", "operation_id": req.args.operation_id},
                              evidence=["e"], error=None)
            async def data_fn(req, ctx):
                if req.args.tool == "data.write":
                    return Result(version=req.version, call_id=req.call_id, success=True,
                                  data={"path": req.args.path, "verified": True}, evidence=["w"], error=None)
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"summary": "JSON"}, evidence=["i"], error=None)
            async def qa_fn(req, ctx):
                if req.args.evidence == ["instruction:bad"]:
                    return Result(version=req.version, call_id=req.call_id, success=True,
                                  data={"verdict": "BLOCKED", "issues": ["uncertain: unverified instruction excerpt"]},
                                  evidence=req.args.evidence, error=None)
                return Result(version=req.version, call_id=req.call_id, success=True,
                              data={"verdict": "PASS", "issues": []}, evidence=req.args.evidence, error=None)
            agent = self.make_agent(gateway, logs, {"ui": ui_fn, "data": data_fn, "qa": qa_fn})
            status = await agent.run(
                "Xu ly phieu chi gui.local va ghi /app/output/answer.json",
                FakeEnvironment(), SimpleNamespace(),
            )
            self.assertEqual(status, "PASS")

if __name__ == "__main__":
    unittest.main()
