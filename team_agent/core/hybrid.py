"""Instruction-only routing and per-run evidence ledger (H0)."""
from dataclasses import dataclass, field
import re
from ..ui.validation import parse_target

_OUTPUT = re.compile(r"/app/output/[\w./-]+\.(?:json|csv|xlsx|txt|png|pdf|jpg|jpeg|docx)\b", re.I)
_HOST = re.compile(r"\b(shop|mail|erp|gui)\.local\b", re.I)
_COPY_DIR = re.compile(r"(/app/output/(?:[\w-]+/)+)<[^/<>]+>(?!\s*/)")
_OUT_DIR = re.compile(r"(/app/output/(?:[\w-]+/)+)")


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
    output_dirs: frozenset[str] = frozenset()
    mutations: frozenset[str] = frozenset()

    @classmethod
    def parse(cls, instruction):
        text = instruction.lower()
        channels = {m if m != "gui" else "gui.local" for m in _HOST.findall(text)}
        if ":99" in text:
            channels.add("xvfb")
        outputs = frozenset(_OUTPUT.findall(instruction))
        raw_copy = {m.group(1) for m in _COPY_DIR.finditer(instruction)
                    if "tương đối" not in m.group(0).lower() and "..." not in m.group(0)}
        all_dirs = set(_OUT_DIR.findall(instruction))
        # Exclude parent dirs of explicit single-file outputs unless the dir itself is referenced with a trailing slash
        explicit_parents = {o.rpartition("/")[0] + "/" for o in outputs}
        out_dirs = {d for d in all_dirs if d not in raw_copy and (d not in explicit_parents or (d + "`") in instruction or (d + " ") in instruction or (d + "<") in instruction or (d + ")") in instruction)}
        dirs = frozenset(raw_copy)
        forbid = bool(channels and not outputs and not dirs and not out_dirs and "/app/output/" in text
                      and re.search(r"không (?:cần |được )?(?:ghi|tạo|nộp|xuất)|do not (?:write|create)", text))
        mutations = channels & {"erp", "xvfb", "gui.local"}
        if "mail" in channels and re.search(r"trả lời|gửi thư|reply|send email", text):
            mutations.add("mail")
        if "shop" in channels and re.search(r"cập nhật|đổi giá|lập phiếu|điều chỉnh|nhập kho|đóng đơn|duyệt|từ chối|hủy đơn", text):
            mutations.add("shop")
        return cls(frozenset(channels), outputs, forbid, dirs, frozenset(out_dirs), frozenset(mutations))

    def guard(self, tool, args):
        if tool == "data.write":
            path = args.get("path")
            if self.forbid_files or not _safe_path(path) or not path.startswith("/app/output/"):
                raise ValueError("outside instructed outputs")
            if path.rpartition("/")[0] + "/" in self.copy_dirs:
                content = args.get("content")
                if isinstance(content, dict) and content.get("operation") == "copy_batch":
                    items = content.get("items")
                    if (not isinstance(items, list) or not items
                            or any(not isinstance(it, dict)
                                   or not _safe_path(it.get("source"))
                                   or str(it.get("source", "")).startswith("/app/output/")
                                   or not _safe_path(it.get("path"))
                                   or str(it.get("path", "")).rpartition("/")[0] + "/" not in self.copy_dirs
                                   for it in items)):
                        raise ValueError("expected a copy from a task input")
                else:
                    source = args.get("source")
                    if (content != {"operation": "copy"} or not _safe_path(source)
                            or source.startswith("/app/output/")):
                        raise ValueError("expected a copy from a task input")
            elif any(path.startswith(d) for d in self.output_dirs):
                pass
            elif (self.outputs or self.copy_dirs or self.output_dirs) and path not in self.outputs:
                raise ValueError("outside instructed outputs")
        target = args.get("target") if tool.startswith("ui.") else None
        artifact = args.get("artifact")
        if tool == "qa.verify" and isinstance(artifact, str) and artifact.startswith("ui:"):
            target = artifact[3:]
        if isinstance(target, str):
            channel, _, _, display = parse_target(target)
            if channel not in self.channels or display not in (None, ":99"):
                raise ValueError("target channel not in instruction")
        if tool == "data.run" and self.channels == {"gui.local"}:
            code = str((args.get("params") or {}).get("code") or "")
            if "web_get(" in code or "web_download(" in code:
                raise ValueError("gui.local task: web apps live ONLY inside Chromium — click links in Chromium, never call web_get/web_download")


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
            if name == "ui_screenshot" and not (self.profile.channels & {"gui.local", "xvfb"}):
                return False
            if name == "ui_act":
                return bool(self.observed)
            return name != "data_write" or not self.profile.forbid_files
        return [item for item in definitions if enabled(item["function"]["name"])]

    def record(self, tool, args, result):
        if tool in {"data.write", "ui.act"}:
            target = args.get("path") if tool == "data.write" else "ui:" + args["target"]
            if result.success and result.data.get("verified"):
                self.verified.discard(target)
                self.copied.discard(target)
                self.written.add(target)
                if tool == "data.write" and args.get("content") == {"operation": "copy"}:
                    self.copied.add(target)
                elif (tool == "data.write" and isinstance(args.get("content"), dict)
                        and args["content"].get("operation") == "copy_batch"
                        and target.rpartition("/")[0] + "/" in self.profile.copy_dirs):
                    self.copied.add(target)
                    self.verified.add(target)
                if (tool == "data.write"
                        and target not in self.profile.outputs
                        and target.rpartition("/")[0] + "/" not in self.profile.copy_dirs
                        and any(target.startswith(d) for d in self.profile.output_dirs)):
                    self.verified.add(target)
                if tool == "ui.act" and args.get("action") not in ("wait", "scroll"):
                    self.actions.add(target)
        if tool == "ui.observe" and result.success:
            self.observed.add(args["target"])
        if tool == "qa.verify":
            target = args["artifact"]
            if result.success and result.data.get("verdict") == "PASS" and args.get("mode","exact") != "schema":
                self.verified.add(target)
                self.repairs.pop(target, None)
            else:
                self.verified.discard(target)
                self.repairs[target] = self.repairs.get(target, 0) + 1
        self.failures = 0 if result.success else self.failures + 1

    def unverified(self):
        needed = self.written | self.profile.outputs
        acted = {parse_target(t[3:])[0] for t in self.actions & self.verified}
        return {
            t for t in needed - self.verified
            if not (t.startswith("ui:") and parse_target(t[3:])[0] in acted)
        }

    def complete(self):
        needed = self.written | self.profile.outputs
        observed = {parse_target(t)[0] for t in self.observed}
        acted = {parse_target(t[3:])[0] for t in self.actions & self.verified}
        copied_dirs = {t.rpartition("/")[0] + "/" for t in self.copied & self.verified}
        out_dirs_ok = all(any(w.startswith(d) for w in self.written) for d in self.profile.output_dirs)
        return bool(needed and not self.unverified() and self.profile.outputs <= self.written
                    and self.profile.channels <= observed and self.profile.mutations <= acted
                    and self.profile.copy_dirs <= copied_dirs and out_dirs_ok
                    and (not self.profile.forbid_files or any(k.startswith("ui:") for k in self.written)))

    def compact(self, messages):
        # Preserve early PDF/document rules; aggressively shrink stale large tool outputs
        # so prompt token volume stays lean and avoids gateway TPM throttling.
        import json as _json
        if len(messages) <= 6:
            return messages
        trimmed = list(messages)
        def _msg_tokens(msg):
            c = msg.get("content")
            if isinstance(c, list):
                return sum(1500 if (isinstance(pt, dict) and pt.get("type") == "image_url")
                           else len(_json.dumps(pt, ensure_ascii=False).encode("utf-8")) // 3
                           for pt in c)
            return len(_json.dumps(msg, ensure_ascii=False).encode("utf-8")) // 3

        raw_est = sum(_msg_tokens(m) for m in trimmed)
        tight = raw_est >= 18_000
        recent_cutoff = max(2, len(trimmed) - (8 if tight else 10))
        html_cutoff = max(2, len(trimmed) - 4)
        data_run_cap = 2400 if tight else 10_000
        for i in range(2, max(recent_cutoff, html_cutoff)):
            m = trimmed[i]
            if m.get("role") == "tool" and isinstance(m.get("content"), str) and len(m["content"]) > 1200:
                try:
                    obj = _json.loads(m["content"])
                    data = obj.get("data") if isinstance(obj, dict) else None
                    if isinstance(data, dict) and "elements" in data:
                        if i >= html_cutoff:
                            continue
                        is_script = str(data.get("state", "")).startswith("script:")
                        text_val = data.get("text") or ""
                        if is_script:
                            if len(text_val) <= 4000:
                                continue
                            new_text = text_val[:2200] + "\n...[truncated]...\n" + text_val[-1200:]
                        else:
                            keep_text = 400
                            if len(text_val) <= keep_text and len(data.get("elements") or []) <= 6:
                                continue
                            new_text = text_val[:keep_text] + ("...[truncated]" if len(text_val) > keep_text else "")
                        compact_data = {
                            "state": data.get("state"),
                            "elements": (data.get("elements") or [])[:6],
                            "text": new_text,
                        }
                        obj = dict(obj, data=compact_data)
                        trimmed[i] = dict(m, content=_json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
                    elif i >= recent_cutoff:
                        continue
                    elif isinstance(data, dict) and "values" in data and len(m["content"]) > 15000:
                        vals = {k: (v[:14000] + "...[truncated]" if isinstance(v, str) and len(v) > 14000 else v)
                                for k, v in data["values"].items()}
                        obj = dict(obj, data=dict(data, values=vals))
                        trimmed[i] = dict(m, content=_json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
                    elif isinstance(data, dict) and "result" in data and len(m["content"]) > data_run_cap:
                        raw_res = _json.dumps(data["result"], ensure_ascii=False, separators=(",", ":"))
                        obj = dict(obj, data={"result_summary": raw_res[:data_run_cap] + "...[truncated older data.run]"})
                        trimmed[i] = dict(m, content=_json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
                except Exception:
                    pass
        est_tokens = sum(_msg_tokens(m) for m in trimmed)
        if est_tokens < 42_000 and len(trimmed) < 160:
            return trimmed
        index = max(2, len(trimmed) - 32)
        while index < len(trimmed) and trimmed[index]["role"] != "assistant":
            index += 1
        if index == len(trimmed):
            return trimmed
        policy_notes = []
        prior_blocks = []
        for j in range(2, index):
            mj = trimmed[j]
            cj = mj.get("content")
            if mj.get("role") == "user" and isinstance(cj, str) and "Preserved extracted document excerpts:" in cj:
                idx_m = cj.find("\nPreserved ")
                if idx_m != -1:
                    prior_blocks.append(cj[idx_m + 1:])
            elif mj.get("role") == "tool" and isinstance(cj, str) and '"values"' in cj:
                try:
                    oj = _json.loads(cj)
                    vals = (oj.get("data") or {}).get("values")
                    if isinstance(vals, dict) and oj.get("success"):
                        ev_tag = ",".join((oj.get("evidence") or [])[:2])
                        full_s = _json.dumps(vals, ensure_ascii=False, separators=(",", ":"))
                        snip = (full_s[:1500] + "...[truncated]..." + full_s[-650:]) if len(full_s) > 2200 else full_s
                        policy_notes.append(f"[{ev_tag}] {snip}")
                except Exception:
                    pass
        note = f"Written {sorted(self.written)}. Verified {sorted(self.verified)}. Outstanding {sorted((self.written | self.profile.outputs) - self.verified)}. Re-observe missing evidence."
        if prior_blocks:
            note += "\n" + prior_blocks[-1][:2600]
        if policy_notes:
            note += "\nPreserved extracted document excerpts:\n" + "\n".join(policy_notes[:2])
        return trimmed[:2] + [{"role": "user", "content": note}] + trimmed[index:]
