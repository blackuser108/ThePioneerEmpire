"""Synthetic fixtures only. No Harbor, network, real files or model calls."""
import unittest
from team_agent.contracts import Request, Result, check

CASES = {
    "data.run": (dict(engine="python", task="sum", inputs=[], params={"items":[1,2]}), dict(result={"sum":3})),
    "ui.screenshot": (dict(target="current"), dict(path="/tmp/s.png", width=800, height=600)),
    "qa.verify": (dict(artifact="csv",expected={"rows":3}, observed={"rows":3}, uncertain=[], evidence=["readback"]),dict(verdict="PASS",issues=[])),
    "doc.extract": (dict(path="/app/files/demo.png", fields=["total"]),
                    dict(values={"total": 42000}, uncertain=[])),
    "data.inspect": (dict(path="/app/files/test.xlsx"),
                     dict(summary="Sheet1 A1:B2", sample=[["id", "qty"]])),
    "data.write": (dict(path="/app/output/test.csv",
                        content={"header": ["field", "value"], "rows": [["total", 42000]]}),
                   dict(path="/app/output/test.csv", verified=True)),
    "ui.observe": (dict(target="current"), dict(state="draft", elements=[dict(id="save", role="button", text="Save")])),
    "ui.act": (dict(target="save", action="click", expected_before="draft",
                    expected_after="saved", operation_id="save-1"),
               dict(state="saved", operation_id="save-1", verified=True)),
}

def fixture(tool, **overrides):
    args, data = CASES[tool]
    req = Request(version="2.1", call_id="demo-" + tool, timeout_ms=5000,
                  args=dict(tool=tool, **args))
    payload = dict(version="2.1", call_id=req.call_id, success=True,
                   data=data, error=None, evidence=["synthetic observation"])
    return req, Result.model_validate(payload | overrides)

class ContractTests(unittest.TestCase):
    def test_roundtrip(self):
        for name in CASES:
            with self.subTest(name=name):
                req, res = fixture(name)
                check(Request.model_validate_json(req.model_dump_json()),
                      Result.model_validate_json(res.model_dump_json()))

    def test_handoff(self):
        req, res = fixture("doc.extract")
        value = check(req, res).data["values"]["total"]
        write, output = fixture("data.write")
        self.assertEqual(write.args.content["rows"], [["total", value]])
        check(write, output)

    def test_documented_d4(self):
        from pathlib import Path
        import re
        blocks = re.findall(r"```json\s*(.*?)```", Path(__file__).with_name("README.md").read_text(encoding="utf8"), re.S)
        doc, csv = (Request.model_validate_json(blocks[i]) for i in (0, 2))
        values = check(doc, Result.model_validate_json(blocks[1])).data["values"]
        check(csv, Result.model_validate_json(blocks[3]))
        self.assertEqual(csv.args.content, {
            "header": ["truong", "gia_tri"],
            "rows": [["tong_tien", values["tong_tien"]], ["ngay", values["ngay"]],
                     ["tong_so_luong", sum(values["so_luong"])]]
        })
        Result.model_validate_json(blocks[4])

    def test_limits(self):
        for tool, data in [
            ("ui.observe", dict(state="ok", elements=["save"])),
            ("data.inspect", dict(summary="ok", sample=[1] * 6)),
            ("doc.extract", dict(values={"total": None}, uncertain=[])),
        ]:
            with self.subTest(tool=tool), self.assertRaises(ValueError):
                check(*fixture(tool, data=data))
        check(*fixture("doc.extract", data=dict(values={"total": None}, uncertain=["total"])))

    def test_unknown_effect(self):
        error = dict(code="UNKNOWN_EFFECT", message="lost reply", retryable=False)
        check(*fixture("ui.act", success=False, error=error, data={}, evidence=[]))
        with self.assertRaises(ValueError):
            fixture("ui.act", success=False, error=error | {"retryable": True})

    def test_rejections(self):
        for name, changes in [
            ("ui.observe", dict(call_id="different")),
            ("data.inspect", dict(evidence=[])),
            ("doc.extract", dict(data={"values": {}, "uncertain": []})),
            ("data.write", dict(data={"path": "/app/output/test.csv", "verified": False})),
            ("ui.act", dict(data={"state": "saved", "operation_id": "other", "verified": True})),
        ]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                check(*fixture(name, **changes))

    def test_bad_request(self):
        req, _ = fixture("data.inspect")
        for changes in [dict(timeout_ms=0), dict(args={"tool": "unknown"}), dict(extra=1)]:
            with self.assertRaises(ValueError):
                Request.model_validate(req.model_dump() | changes)

if __name__ == "__main__":
    unittest.main()
