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
    gui_no_local_docs: bool = False
    array_keys: frozenset[str] = frozenset()
    non_null_array_keys: frozenset[str] = frozenset()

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
        gui_no_local_docs = (
            channels == {"gui.local"}
            and not re.search(r"/app/(?:files|ho_so|config|logs|backup|chia_se|du_lieu_cu)\b", instruction, re.I)
        )
        arr_keys, non_null_arr = set(), set()
        for blk in re.findall(r"```json\s*(\{.*?\})\s*```", instruction, re.S | re.I):
            for km in re.finditer(r'"([A-Za-z_][\w-]*)"\s*:\s*\[', blk):
                kname = km.group(1)
                depth = 1
                pos = km.end()
                while pos < len(blk) and depth > 0:
                    ch_b = blk[pos]
                    if ch_b == "[":
                        depth += 1
                    elif ch_b == "]":
                        depth -= 1
                    pos += 1
                arr_keys.add(kname)
                if not re.match(r"\s*\|\s*null\b", blk[pos:pos + 24], re.I):
                    non_null_arr.add(kname)
        return cls(
            frozenset(channels), outputs, forbid, dirs, frozenset(out_dirs),
            frozenset(mutations), gui_no_local_docs, frozenset(arr_keys), frozenset(non_null_arr),
        )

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
            if isinstance(path, str) and path.lower().endswith(".json") and isinstance(args.get("content"), dict) and self.array_keys:
                for kname, kval in args["content"].items():
                    if kname in self.array_keys and isinstance(kval, str):
                        raise ValueError(f"JSON key {kname!r} must be a JSON array [...] per instruction schema (use [] when empty, never {kval!r})")
                    if kname in self.non_null_array_keys and kval is None:
                        raise ValueError(f"JSON key {kname!r} must be a JSON array [...] per instruction schema (use [] when empty, never null)")
                    if (kname in self.array_keys and isinstance(kval, list) and len(kval) == 1
                            and isinstance(kval[0], str)
                            and kval[0].strip().lower() in {"không", "khong", "none", "null", "n/a", "na", "không có", "khong co", ""}):
                        raise ValueError(f"JSON array {kname!r} must be empty [] when there are no items, never {kval!r}")
        target = args.get("target") if tool.startswith("ui.") else None
        artifact = args.get("artifact")
        if tool == "qa.verify" and isinstance(artifact, str) and artifact.startswith("ui:"):
            target = artifact[3:]
        if isinstance(target, str):
            channel, _, _, display = parse_target(target)
            if channel not in self.channels or display not in (None, ":99"):
                raise ValueError(f"target channel {channel!r} not in instruction (allowed: {sorted(self.channels)})")
        if tool == "data.run" and self.channels == {"gui.local"}:
            code = str((args.get("params") or {}).get("code") or "")
            if "web_get(" in code or "web_download(" in code:
                raise ValueError("gui.local task: web apps live ONLY inside Chromium — click links in Chromium, never call web_get/web_download")
        if tool == "doc.extract" and self.gui_no_local_docs:
            raise ValueError("Pure gui.local task has no local /app/files documents — view attachments directly inside Chromium instead of calling doc_extract")


@dataclass
class RunState:
    profile: TaskProfile
    written: set = field(default_factory=set)
    verified: set = field(default_factory=set)
    observed: set = field(default_factory=set)
    observed_order: list = field(default_factory=list)
    actions: set = field(default_factory=set)
    copied: set = field(default_factory=set)
    repairs: dict = field(default_factory=dict)
    citation_retries: dict = field(default_factory=dict)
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
            if args["target"] in self.observed_order:
                self.observed_order.remove(args["target"])
            self.observed_order.append(args["target"])
        if tool == "qa.verify":
            target = args["artifact"]
            if result.success and result.data.get("verdict") == "PASS" and args.get("mode","exact") != "schema":
                self.verified.add(target)
                self.repairs.pop(target, None)
                self.citation_retries.pop(target, None)
            else:
                self.verified.discard(target)
                issues = result.data.get("issues") if (result.success and isinstance(result.data, dict)) else []
                non_hint = [iss for iss in issues if not str(iss).startswith("hint:")]
                citation_only = (
                    result.success
                    and result.data.get("verdict") == "BLOCKED"
                    and bool(non_hint)
                    and all(
                        any(tok in str(iss) for tok in (
                            "expected has no independent source",
                            "not an independent input",
                        ))
                        for iss in non_hint
                    )
                )
                if citation_only:
                    cnt = self.citation_retries.get(target, 0) + 1
                    self.citation_retries[target] = cnt
                    if cnt >= 3:
                        self.repairs[target] = self.repairs.get(target, 0) + 1
                else:
                    self.repairs[target] = self.repairs.get(target, 0) + 1
        self.failures = 0 if result.success else self.failures + 1

    def unverified(self):
        needed = self.written | self.profile.outputs
        acted = ({parse_target(t[3:])[0] for t in self.actions} & {parse_target(t[3:])[0] for t in self.verified if t.startswith('ui:')})
        return {
            t for t in needed - self.verified
            if not (t.startswith("ui:") and parse_target(t[3:])[0] in acted)
        }

    def complete(self):
        needed = self.written | self.profile.outputs
        observed = {parse_target(t)[0] for t in self.observed}
        acted = ({parse_target(t[3:])[0] for t in self.actions} & {parse_target(t[3:])[0] for t in self.verified if t.startswith('ui:')})
        copied_dirs = {t.rpartition("/")[0] + "/" for t in self.copied & self.verified}
        out_dirs_ok = all(any(w.startswith(d) for w in self.written) for d in self.profile.output_dirs)
        return bool(needed and not self.unverified() and self.profile.outputs <= self.written
                    and self.profile.channels <= observed and self.profile.mutations <= acted
                    and self.profile.copy_dirs <= copied_dirs and out_dirs_ok
                    and (not self.profile.forbid_files or any(k.startswith("ui:") for k in self.written)))

    def compact(self, messages, force=False):
        # Preserve early PDF/document rules and SPA blueprints; shrink stale large tool
        # outputs so prompt tokens stay lean and avoid gateway 64K overflow/TPM throttling.
        import json as _json
        if not force and len(messages) <= 6:
            return messages
        trimmed = list(messages)

        def _msg_tokens(msg):
            c = msg.get("content")
            if isinstance(c, list):
                return sum(1500 if (isinstance(pt, dict) and pt.get("type") == "image_url")
                           else len(_json.dumps(pt, ensure_ascii=False).encode("utf-8")) // 3
                           for pt in c)
            return len(_json.dumps(msg, ensure_ascii=False).encode("utf-8")) // 3

        def _truncate_tool(msg, *, script_cap, pdf_cap, data_run_cap, older_cap, allow_recent_html):
            content = msg.get("content")
            if msg.get("role") != "tool" or not isinstance(content, str) or len(content) <= 1200:
                return msg
            try:
                obj = _json.loads(content)
            except Exception:
                return msg
            data = obj.get("data") if isinstance(obj, dict) else None
            if not isinstance(data, dict):
                return msg
            if set(data) == {"summary"} and isinstance(data["summary"], str):
                if len(data["summary"]) <= older_cap + 20:
                    return msg
                obj = dict(obj, data={"summary": data["summary"][:older_cap] + "...[truncated]"})
                return dict(msg, content=_json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
            if set(data) == {"result_summary"} and isinstance(data["result_summary"], str):
                if len(data["result_summary"]) <= data_run_cap + 32:
                    return msg
                obj = dict(obj, data={"result_summary": data["result_summary"][:data_run_cap] + "...[truncated older data.run]"})
                return dict(msg, content=_json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
            if "elements" in data:
                is_script = str(data.get("state", "")).startswith("script:")
                keep_text = script_cap if is_script else 400
                text_val = data.get("text") or ""
                if is_script and len(text_val) <= keep_text + 20:
                    return msg
                if not is_script and len(text_val) <= 420 and len(data.get("elements") or []) <= 6:
                    return msg
                compact_data = {
                    "state": data.get("state"),
                    "elements": (data.get("elements") or [])[:6],
                    "text": text_val[:keep_text] + ("...[truncated]" if len(text_val) > keep_text else ""),
                }
                obj = dict(obj, data=compact_data)
                return dict(msg, content=_json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
            if "values" in data and isinstance(data["values"], dict):
                if len(content) <= pdf_cap + 500:
                    return msg
                vals = {
                    k: (v[:pdf_cap] + "...[truncated]" if isinstance(v, str) and len(v) > pdf_cap else v)
                    for k, v in data["values"].items()
                }
                obj = dict(obj, data=dict(data, values=vals))
                return dict(msg, content=_json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
            if "result" in data:
                if len(content) <= data_run_cap:
                    return msg
                raw_res = _json.dumps(data["result"], ensure_ascii=False, separators=(",", ":"))
                obj = dict(obj, data={"result_summary": raw_res[:data_run_cap] + "...[truncated older data.run]"})
                return dict(msg, content=_json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
            if len(content) > older_cap:
                raw_data = _json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                obj = dict(obj, data={"summary": raw_data[:older_cap] + "...[truncated]"})
                return dict(msg, content=_json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
            return msg

        raw_est = sum(_msg_tokens(m) for m in trimmed)
        tight = force or raw_est >= 16_000
        recent_cutoff = max(2, len(trimmed) - (4 if force else (8 if tight else 10)))
        html_cutoff = max(2, len(trimmed) - (2 if force else 4))
        script_cap = 4_000 if force else 14_000
        pdf_cap = 4_000 if force else 10_000
        data_run_cap = 1_500 if (force or tight) else 10_000
        older_cap = 1_500
        upper = len(trimmed) if force else max(recent_cutoff, html_cutoff)
        for i in range(2, upper):
            m = trimmed[i]
            if (tight or force) and i < recent_cutoff and m.get("role") == "assistant" and m.get("tool_calls"):
                new_m = m
                ac = m.get("content")
                _is_policy_note = isinstance(ac, str) and bool(re.search(r"điều\s+\d|quy\s*chế|quy\s*che|chính\s*sách|thể\s*lệ|policy", ac, re.I))
                _ac_cap = (1800 if _is_policy_note else 850) if (not force and (self.profile.channels & {"gui.local", "xvfb"})) else 400
                if isinstance(ac, str) and len(ac) > _ac_cap + 20:
                    new_m = dict(new_m, content=ac[:_ac_cap].rstrip() + "...[trimmed]")
                tcs = m.get("tool_calls") or []
                new_tcs = None
                for idx_tc, tc in enumerate(tcs):
                    fn = tc.get("function") if isinstance(tc, dict) else None
                    if (isinstance(fn, dict) and fn.get("name") == "data_run"
                            and isinstance(fn.get("arguments"), str) and len(fn["arguments"]) > 1200):
                        try:
                            parsed_a = _json.loads(fn["arguments"])
                        except Exception:
                            parsed_a = None
                        if isinstance(parsed_a, dict):
                            p_obj = parsed_a.get("params") if isinstance(parsed_a.get("params"), dict) else {}
                            raw_code = str(p_obj.get("code") or "")
                            code_head = raw_code[:160].rstrip()
                            code_compact = (code_head + "\n# (older lines compacted)") if code_head else "# (compacted)"
                            compact_a = _json.dumps({
                                "engine": str(parsed_a.get("engine") or "python"),
                                "task": str(parsed_a.get("task") or "transform")[:80],
                                "inputs": list(parsed_a.get("inputs") or [])[:6],
                                "params": {
                                    "operation": str(p_obj.get("operation") or "transform"),
                                    "code": code_compact,
                                },
                            }, ensure_ascii=False, separators=(",", ":"))
                            if new_tcs is None:
                                new_tcs = list(tcs)
                            new_tcs[idx_tc] = dict(tc, function=dict(fn, arguments=compact_a))
                if new_tcs is not None:
                    new_m = dict(new_m, tool_calls=new_tcs)
                if new_m is not m:
                    trimmed[i] = new_m
                continue
            if m.get("role") != "tool" or not isinstance(m.get("content"), str):
                continue
            try:
                peek = _json.loads(m["content"])
                pdata = peek.get("data") if isinstance(peek, dict) else None
            except Exception:
                continue
            if not isinstance(pdata, dict):
                continue
            if "elements" in pdata:
                is_script = str(pdata.get("state", "")).startswith("script:")
                if not force and not is_script and i >= html_cutoff:
                    continue
                trimmed[i] = _truncate_tool(
                    m, script_cap=script_cap, pdf_cap=pdf_cap,
                    data_run_cap=data_run_cap, older_cap=older_cap,
                    allow_recent_html=force,
                )
            elif i < recent_cutoff or force:
                if not force and not tight and "result" not in pdata and "values" not in pdata:
                    continue
                trimmed[i] = _truncate_tool(
                    m, script_cap=script_cap, pdf_cap=pdf_cap,
                    data_run_cap=data_run_cap, older_cap=older_cap,
                    allow_recent_html=force,
                )

        # Leave ~5.6k headroom below 64K for _OPENAI_TOOLS schema (~1.5k) and max_tokens (4k/8k).
        est_tokens = sum(_msg_tokens(m) for m in trimmed)
        threshold = 18_000 if force else 26_000
        if est_tokens < threshold and (force or len(trimmed) < 160):
            return trimmed

        pinned_parts = []
        seen_keys = set()
        last_data_runs = []
        for m in trimmed[2:]:
            if m.get("role") != "tool" or not isinstance(m.get("content"), str):
                continue
            try:
                parsed_m = _json.loads(m["content"]) or {}
                pdata = parsed_m.get("data")
            except Exception:
                continue
            if not isinstance(pdata, dict):
                continue
            st_key = str(pdata.get("state", ""))
            if st_key.startswith("script:") and st_key not in seen_keys:
                seen_keys.add(st_key)
                txt = str(pdata.get("text") or "")
                if txt:
                    pinned_parts.append(f"[{st_key}] {txt[:4000]}")
            elif "values" in pdata and isinstance(pdata["values"], dict):
                raw_v = _json.dumps(pdata["values"], ensure_ascii=False, separators=(",", ":"))
                sig = raw_v[:40]
                if sig not in seen_keys and len([k for k in seen_keys if not k.startswith("script:")]) < 6:
                    seen_keys.add(sig)
                    pinned_parts.append(f"[doc] {raw_v[:6000]}")
            elif parsed_m.get("success") is True and ("result" in pdata or "result_summary" in pdata):
                raw_r = (
                    pdata["result_summary"]
                    if isinstance(pdata.get("result_summary"), str)
                    else _json.dumps(pdata.get("result"), ensure_ascii=False, separators=(",", ":"))
                )
                if len(raw_r) >= 40:
                    last_data_runs.append(raw_r[:2500])
        for dr in last_data_runs[-4:]:
            pinned_parts.append(f"[data_run] {dr}")
        done_ops = sorted(self.actions)[-25:]
        ops_str = f" Completed ops (DO NOT repeat): {done_ops}." if done_ops else ""
        note = f"Written {sorted(self.written)}. Verified {sorted(self.verified)}. Outstanding {sorted((self.written | self.profile.outputs) - self.verified)}.{ops_str} Re-observe missing evidence."
        if pinned_parts:
            pinned_blob = "\n".join(pinned_parts)[:(8500 if force else 16000)]
            note += "\nPinned earlier facts (do NOT re-extract):\n" + pinned_blob
        tail_sizes = (12, 8, 4, 2) if force else (20,)
        result = trimmed
        for tail in tail_sizes:
            index = max(2, len(trimmed) - tail)
            # Advance to next assistant message so no orphan role="tool" leads the kept tail.
            while index < len(trimmed) and trimmed[index].get("role") != "assistant":
                index += 1
            if index >= len(trimmed):
                continue
            candidate = trimmed[:2] + [{"role": "user", "content": note}] + trimmed[index:]
            result = candidate
            if not force or sum(_msg_tokens(m) for m in candidate) <= threshold:
                return candidate
        return result
