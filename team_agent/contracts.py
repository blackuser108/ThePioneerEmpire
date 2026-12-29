from typing import Annotated, Literal, Protocol
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

Text = Annotated[str, Field(min_length=1)]
Path = Annotated[str, Field(pattern=r"^/app/")]
Output = Annotated[str, Field(pattern=r"^/app/output/.+")]

class Extract(Model):
    tool: Literal["doc.extract"]
    path: Annotated[str, Field(pattern=r"^/(app|tmp)/.+")]
    extra_paths: list[Annotated[str, Field(pattern=r"^/(app|tmp)/.+")]] | None = None
    fields: list[Text] = Field(min_length=1)
    pages: list[Annotated[int, Field(gt=0)]] | None = None

class Inspect(Model):
    tool: Literal["data.inspect"]
    path: Path

class Write(Model):
    tool: Literal["data.write"]
    path: Output
    content: JsonValue
    source: Path | None = None

class Observe(Model):
    tool: Literal["ui.observe"]
    target: Text

class Act(Model):
    tool: Literal["ui.act"]
    target: Text
    action: Literal["click", "type", "key", "scroll", "drag", "double_click", "wait"]
    value: str = ""
    expected_before: Text
    expected_after: Text
    operation_id: Text

class Run(Model):
    tool: Literal["data.run"]
    engine: Literal["python", "excel", "sql", "linux"]
    task: Text
    inputs: list[Text]
    params: dict[str, JsonValue]

class Shot(Model):
    tool: Literal["ui.screenshot"]
    target: Text

class Verify(Model):
    tool: Literal["qa.verify"]
    artifact: Text
    expected: dict[str, JsonValue] = Field(min_length=1)
    observed: dict[str, JsonValue]
    evidence: list[Text]
    uncertain: list[Text]

    mode: Literal["exact", "subset", "schema", "numeric"] = "exact"
    tolerance: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def valid_comparison(self):
        from .data.validation import matches_type
        if self.mode == "schema":
            for kind in self.expected.values():
                if kind not in ("string", "integer", "number", "boolean", "object", "array", "null"):
                    raise ValueError("unknown field type (mode=schema expects JSON type names; use mode=exact or subset for real values)")
        if self.mode == "numeric":
            if self.tolerance is None or not all(matches_type(v, "number") for v in self.expected.values()):
                raise ValueError("numeric requires numbers and an explicit tolerance")
        elif self.tolerance is not None:
            raise ValueError("tolerance only applies to numeric")
        return self


class Request(Model):
    version: Literal["2.1"]
    call_id: Text
    timeout_ms: int = Field(gt=0, le=600000)
    args: Annotated[Extract | Inspect | Write | Observe | Act | Run | Shot | Verify, Field(discriminator="tool")]

class Failure(Model):
    code: Literal["INVALID_INPUT", "UNAVAILABLE", "AMBIGUOUS", "TIMEOUT",
                  "STATE_CHANGED", "UNKNOWN_EFFECT", "VERIFY_FAILED", "INTERNAL"]
    message: Text
    retryable: bool

class Result(Model):
    version: Literal["2.1"]
    call_id: Text
    success: bool
    data: dict[str, JsonValue]
    evidence: list[Text]
    error: Failure | None

    @model_validator(mode="after")
    def consistent(self):
        if self.success != (self.error is None):
            raise ValueError("success must match absence of error")
        if self.success and not self.evidence:
            raise ValueError("success requires evidence")
        if self.error and self.error.code == "UNKNOWN_EFFECT" and self.error.retryable:
            raise ValueError("observe before deciding whether to repeat")
        return self

class Context(Protocol):
    async def exec(self, command: str, timeout_ms: int) -> tuple[int, str, str]: ...
    async def infer(self, prompt: str, images: list[str], timeout_ms: int) -> str: ...

class Handler(Protocol):
    async def __call__(self, req: Request, ctx: Context) -> Result: ...

REQUIRED = {
    "data.run": {"result": dict},
    "ui.screenshot": {"path": str, "width": int, "height": int},
    "qa.verify": {"verdict": str, "issues": list},
    "doc.extract": {"values": dict, "uncertain": list},
    "data.inspect": {"summary": str, "sample": list},
    "data.write": {"path": str, "verified": bool},
    "ui.observe": {"state": str, "elements": list},
    "ui.act": {"state": str, "operation_id": str, "verified": bool},
}

def check(req: Request, res: Result) -> Result:
    if res.call_id != req.call_id:
        raise ValueError("wrong call_id")
    if not res.success:
        return res
    a, d = req.args, res.data
    for key, kind in REQUIRED[a.tool].items():
        if not isinstance(d.get(key), kind):
            raise ValueError(f"missing or invalid {key}")
    if isinstance(a, Extract) and set(a.fields) != set(d["values"]):
        raise ValueError("wrong fields")
    if isinstance(a, Extract):
        names = d["uncertain"]
        if (any(not isinstance(k, str) for k in names)
                or len(names) != len(set(names))
                or set(names) != {k for k, v in d["values"].items() if v is None}):
            raise ValueError("uncertain must identify exactly the null fields")
    if isinstance(a, Inspect) and len(d["sample"]) > 5:
        raise ValueError("sample exceeds five rows")
    if isinstance(a, Observe):
        for item in d["elements"]:
            if (not isinstance(item, dict)
                    or not all(isinstance(item.get(k), str) for k in ("id", "role", "text"))
                    or not item["id"] or not item["role"]):
                raise ValueError("invalid element")
    if isinstance(a, Verify):
        from .data.validation import compare
        if d["verdict"] not in ("PASS","REPAIR","BLOCKED"):
            raise ValueError("invalid verdict")
        if (d["verdict"] == "PASS") != (not d["issues"]):
            raise ValueError("issues inconsistent with verdict")
        if d["verdict"] != compare(a)[0]:
            raise ValueError("unsupported QA verdict")
    if isinstance(a, Shot) and (not d["path"].startswith(("/app/", "/tmp/"))
            or any(type(d[k]) != int or d[k] <= 0 for k in ("width","height"))):
        raise ValueError("invalid screenshot")
    if isinstance(a, Write) and d["path"] != a.path:
        raise ValueError("wrong output path")
    if isinstance(a, Act) and d["operation_id"] != a.operation_id:
        raise ValueError("wrong operation_id")
    if isinstance(a, (Write, Act)) and not d["verified"]:
        raise ValueError("unverified mutation")
    return res
