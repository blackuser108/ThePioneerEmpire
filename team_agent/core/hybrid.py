"""Instruction-only routing and per-run evidence ledger (H0)."""
from dataclasses import dataclass, field
import re
from ..ui.validation import parse_target

_OUTPUT = re.compile(r"/app/output/[\w./-]+\.(?:json|csv|xlsx|txt|png|pdf|jpg|jpeg|docx)\b", re.I)
_HOST = re.compile(r"\b(shop|mail|erp|gui)\.local\b", re.I)
_COPY_DIR = re.compile(r"(/app/output/(?:[\w-]+/)+)<[^/<>]+>")


def _safe_path(path):
    return (isinstance(path, str) and path.startswith("/app/")
            and not re.search(r"[\\:<>\x00-\x1f]", path)
            and all(part and not part.startswith(".") for part in path.split("/")[1:]))


@dataclass(frozen=True)
class TaskProfile:
    channels: frozenset[str]
    outputs: frozenset[str]
    forbid_files: bool
    copy_dirs: frozenset[str] = frozenset()
    mutations: frozenset[str] = frozenset()

    @classmethod
    def parse(cls, instruction):
        text = instruction.lower()
        channels = {m if m != "gui" else "gui.local" for m in _HOST.findall(text)}
        if ":99" in text:
            channels.add("xvfb")
        outputs = frozenset(_OUTPUT.findall(instruction))
        dirs = frozenset(_COPY_DIR.findall(instruction))
        forbid = bool(channels and not outputs and not dirs and "/app/output/" in text
                      and re.search(r"không (?:cần |được )?(?:ghi|tạo|nộp|xuất)|do not (?:write|create)", text))
        mutations = channels & {"erp", "xvfb", "gui.local"}
        if "mail" in channels and re.search(r"trả lời|gửi thư|reply|send email", text):
            mutations.add("mail")
        return cls(frozenset(channels), outputs, forbid, dirs, frozenset(mutations))

    def guard(self, tool, args):
        if tool == "data.write":
            path = args.get("path")
            if self.forbid_files or not _safe_path(path) or not path.startswith("/app/output/"):
                raise ValueError("outside instructed outputs")
            if path.rpartition("/")[0] + "/" in self.copy_dirs:
                source = args.get("source")
                if (args.get("content") != {"operation": "copy"} or not _safe_path(source)
                        or source.startswith("/app/output/")):
                    raise ValueError("expected a copy from a task input")
            elif (self.outputs or self.copy_dirs) and path not in self.outputs:
                raise ValueError("outside instructed outputs")
        target = args.get("target") if tool.startswith("ui.") else None
        artifact = args.get("artifact")
        if tool == "qa.verify" and isinstance(artifact, str) and artifact.startswith("ui:"):
            target = artifact[3:]
        if isinstance(target, str):
            channel, _, _, display = parse_target(target)
            if channel not in self.channels or display not in (None, ":99"):
                raise ValueError("target channel not in instruction")


@dataclass
class RunState:
    profile: TaskProfile
    written: set = field(default_factory=set)
    verified: set = field(default_factory=set)
    observed: set = field(default_factory=set)
    actions: set = field(default_factory=set)
    copied: set = field(default_factory=set)
    repairs: dict = field(default_factory=dict)
    ids: set = field(default_factory=set)
    failures: int = 0

    def tools(self, definitions):
        def enabled(name):
            if name.startswith("ui_") and not self.profile.channels:
                return False
            if name == "ui_act":
                return bool(self.observed)
            return name != "data_write" or not self.profile.forbid_files
        return [item for item in definitions if enabled(item["function"]["name"])]

    def record(self, tool, args, result):
        if tool in {"data.write", "ui.act"}:
            target = args.get("path") if tool == "data.write" else "ui:" + args["target"]
            self.verified.discard(target)
            self.copied.discard(target)
            self.actions.discard(target)
            if result.success and result.data.get("verified"):
                self.written.add(target)
                if tool == "data.write" and args.get("content") == {"operation": "copy"}:
                    self.copied.add(target)
                if tool == "ui.act" and args.get("action") not in ("wait", "scroll"):
                    self.actions.add(target)
        if tool == "ui.observe" and result.success:
            self.observed.add(args["target"])
        if tool == "qa.verify":
            target = args["artifact"]
            if result.success and result.data.get("verdict") == "PASS" and args.get("mode","exact") != "schema":
                self.verified.add(target)
            else:
                self.verified.discard(target)
                self.repairs[target] = self.repairs.get(target, 0) + 1
        self.failures = 0 if result.success else self.failures + 1

    def complete(self):
        needed = self.written | self.profile.outputs
        observed = {parse_target(t)[0] for t in self.observed}
        acted = {parse_target(t[3:])[0] for t in self.actions & self.verified}
        copied_dirs = {t.rpartition("/")[0] + "/" for t in self.copied & self.verified}
        return bool(needed and needed <= self.verified and self.profile.outputs <= self.written
                    and self.profile.channels <= observed and self.profile.mutations <= acted
                    and self.profile.copy_dirs <= copied_dirs
                    and (not self.profile.forbid_files or any(k.startswith("ui:") for k in self.written)))

    def compact(self, messages):
        # Keep only complete assistant/tool exchanges. Never retain an old screenshot.
        if len(messages) < 13:
            return messages
        index = len(messages) - 10
        while index < len(messages) and messages[index]["role"] != "assistant":
            index += 1
        if index == len(messages):
            return messages
        note = f"Written {sorted(self.written)}. Verified {sorted(self.verified)}. Outstanding {sorted((self.written | self.profile.outputs) - self.verified)}. Re-observe missing evidence."
        return messages[:2] + [{"role": "user", "content": note}] + messages[index:]
