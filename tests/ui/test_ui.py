"""Synthetic fixtures for team_agent.ui across web shop/ERP/mail, gui.local, and Xvfb."""
import json
import shlex
import unittest
from team_agent.contracts import Act, Observe, Request, Result, check
from team_agent.core import Core
from team_agent.ui import handle as ui_handle
from team_agent.ui.validation import confirmed


class FakeUiContext:
    def __init__(self, records=None, allowed_channels=None):
        self.records = records or {}
        self.allowed_channels = allowed_channels
        self.active_target = None
        self.window_changed = False
        self.stale_next_observe = False
        self.next_seq = 1
        self.force_seq = None
        self.fail_mode = None  # "act_timeout" | "act_corrupt" | "post_window_switch"
        self.bad_shot_path = None
        self.secret_banner = ""
        self.calls = []
        self.dispatches = []

    async def exec(self, command: str, timeout_ms: int) -> tuple[int, str, str]:
        parts = shlex.split(command)
        payload = json.loads(parts[-1])
        self.calls.append(payload)
        op = payload["op"]
        target = payload["target"]
        rec_id = payload["record_id"]

        if op == "observe":
            if self.stale_next_observe:
                self.stale_next_observe = False
                return 0, json.dumps({"state": "draft", "elements": [], "stale": True}), ""
            rec = self.records.get(target, {"state": "unknown", "elements": [], "record_id": rec_id})
            seq = self.force_seq if self.force_seq is not None else self.next_seq
            self.next_seq += 1
            resp = {
                "state": rec["state"],
                "elements": rec["elements"],
                "record_id": rec.get("record_id", rec_id),
                "seq": seq,
                "window_changed": self.window_changed,
                "active_target": self.active_target or target,
                "evidence": f"{payload['channel']} readback {rec_id} {self.secret_banner}".strip(),
            }
            return 0, json.dumps(resp), ""

        if op == "screenshot":
            path = self.bad_shot_path or f"/tmp/{payload['channel'].replace('.', '_')}_shot.png"
            resp = {
                "path": path,
                "width": 1280,
                "height": 720,
                "record_id": rec_id,
                "window_changed": self.window_changed,
                "active_target": self.active_target or target,
                "evidence": f"shot {payload['channel']} {self.secret_banner}".strip(),
            }
            return 0, json.dumps(resp), ""

        if op == "act":
            self.dispatches.append(payload)
            if self.fail_mode == "act_timeout":
                self.fail_mode = None
                if payload.get("apply_on_timeout", True) and target in self.records:
                    self.records[target]["state"] = payload["expected_after"]
                raise TimeoutError("simulated lost reply")
            if self.fail_mode == "act_corrupt":
                self.fail_mode = None
                return 0, "{truncated", "io reset"
            if self.fail_mode == "post_window_switch":
                self.fail_mode = None
                self.window_changed = True
                return 0, json.dumps({"ok": True}), ""
            if target in self.records:
                self.records[target]["state"] = payload["expected_after"]
            return 0, json.dumps({"ok": True}), ""

        return 1, "{}", f"unknown op {op}"


def _el(eid, role="button", text="Go", enabled=True, visible=True):
    return {"id": eid, "role": role, "text": text, "enabled": enabled, "visible": visible}


class UiTests(unittest.IsolatedAsyncioTestCase):
    async def test_five_channels_end_to_end(self):
        cases = [
            ("shop:order/101#cancel", "open", "cancelled", "click", "duplicate_order", None),
            ("erp:po/42#approve", "pending", "approved", "click", "", None),
            ("mail:thread/cand-7#send", "latest:m1|open", "sent:m1", "type", "Interview 10:00", None),
            ("gui.local:app-1#save", "dirty", "saved", "click", "", None),
            ("xvfb:99:report-win#export", "ready", "exported", "key", "Ctrl+S", ":99"),
        ]
        for idx, (target, before, after, action, value, display) in enumerate(cases):
            eid = target.split("#", 1)[1]
            ctx = FakeUiContext({target: {"state": before, "elements": [_el(eid)]}})
            core = Core(ctx)
            obs = await core.call(tool="ui.observe", target=target)
            self.assertTrue(obs.success)
            self.assertEqual(obs.data["state"], before)

            shot = await core.call(tool="ui.screenshot", target=target)
            self.assertTrue(shot.success)
            self.assertTrue(shot.data["path"].startswith("/tmp/"))

            act = await core.call(
                tool="ui.act", target=target, action=action, value=value,
                expected_before=before, expected_after=after, operation_id=f"op-{idx}",
            )
            self.assertTrue(act.success)
            self.assertTrue(act.data["verified"])
            self.assertEqual(act.data["state"], after)
            self.assertEqual(len(ctx.dispatches), 1)
            if display:
                self.assertEqual(ctx.dispatches[0]["display"], display)

    async def test_stale_observation_and_stale_precheck(self):
        target = "shop:order/200#cancel"
        ctx = FakeUiContext({target: {"state": "shipped", "elements": [_el("cancel")]}})
        ctx.stale_next_observe = True
        core = Core(ctx)

        stale_obs = await core.call(tool="ui.observe", target=target)
        self.assertFalse(stale_obs.success)
        self.assertEqual(stale_obs.error.code, "STATE_CHANGED")

        act_req = Act(tool="ui.act", target=target, action="click",
                      expected_before="open", expected_after="cancelled", operation_id="op-stale")
        obs_req = Observe(tool="ui.observe", target=target)
        stale_res = Result(version="2.1", call_id="c1", success=True,
                           data={"state": "cancelled", "elements": [], "stale": True},
                           evidence=["cached"], error=None)
        self.assertFalse(confirmed(act_req, obs_req, stale_res))

        # Pre-act check detects record is already 'shipped' != 'open' and aborts before dispatch.
        act = await core.call(tool="ui.act", target=target, action="click",
                              expected_before="open", expected_after="cancelled", operation_id="op-stale-act")
        self.assertFalse(act.success)
        self.assertEqual(act.error.code, "STATE_CHANGED")
        self.assertEqual(len(ctx.dispatches), 0)

        # Regressing observation sequence is rejected as stale.
        ok_obs = await core.call(tool="ui.observe", target=target)
        self.assertTrue(ok_obs.success)
        ctx.force_seq = 0
        old_obs = await core.call(tool="ui.observe", target=target)
        self.assertFalse(old_obs.success)
        self.assertEqual(old_obs.error.code, "STATE_CHANGED")

    async def test_lost_reply_unknown_effect_and_recovery(self):
        target = "erp:po/77#approve"
        ctx = FakeUiContext({target: {"state": "pending", "elements": [_el("approve")]}})
        ctx.fail_mode = "act_timeout"
        core = Core(ctx)

        res = await core.call(tool="ui.act", target=target, action="click",
                              expected_before="pending", expected_after="approved", operation_id="op-erp-77")
        self.assertFalse(res.success)
        self.assertEqual(res.error.code, "UNKNOWN_EFFECT")
        self.assertFalse(res.error.retryable)
        self.assertTrue(core.blocked)
        self.assertEqual(len(ctx.dispatches), 1)

        # Neither Core nor direct ui_handle allows another mutation while pending.
        with self.assertRaises(ValueError):
            await core.call(tool="ui.act", target=target, action="click",
                            expected_before="pending", expected_after="approved", operation_id="op-erp-77-new")
        direct_req = Request(version="2.1", call_id="direct-1", timeout_ms=5000,
                             args=dict(tool="ui.act", target=target, action="click",
                                       expected_before="pending", expected_after="approved", operation_id="op-direct"))
        direct_res = check(direct_req, await ui_handle(direct_req, ctx))
        self.assertEqual(direct_res.error.code, "UNKNOWN_EFFECT")
        self.assertEqual(len(ctx.dispatches), 1)

        # Observing another target or a stale target does not unblock.
        ctx.records["erp:po/99#approve"] = {"state": "approved", "elements": []}
        await core.call(tool="ui.observe", target="erp:po/99#approve")
        self.assertTrue(core.blocked)

        # Fresh observation on the pending target shows approved -> unblocks.
        obs = await core.call(tool="ui.observe", target=target)
        self.assertTrue(obs.success)
        self.assertEqual(obs.data["state"], "approved")
        self.assertFalse(core.blocked)

    async def test_lost_reply_corrupt_and_unapplied_blocks_safely(self):
        target = "mail:thread/cand-9#send"
        ctx = FakeUiContext({target: {"state": "open", "elements": [_el("send")]}})
        ctx.fail_mode = "act_corrupt"
        core = Core(ctx)

        async def plan(c, issues):
            await c.call(tool="ui.act", target=target, action="click",
                         expected_before="open", expected_after="sent", operation_id="op-mail-9")
            return dict(artifact="mail", expected={"state": "sent"}, observed={"state": "open"},
                        evidence=["readback"], uncertain=[])

        verdict = await core.run(plan)
        self.assertEqual(verdict, "BLOCKED")
        self.assertTrue(core.blocked)
        self.assertEqual(len(ctx.dispatches), 1)

    async def test_window_switch_before_during_after(self):
        target = "xvfb:99:win-1#submit"
        ctx = FakeUiContext({target: {"state": "ready", "elements": [_el("submit")]}})
        ctx.active_target = "gui.local:popup"
        ctx.window_changed = True
        core = Core(ctx)

        obs = await core.call(tool="ui.observe", target=target)
        self.assertFalse(obs.success)
        self.assertEqual(obs.error.code, "STATE_CHANGED")

        shot = await core.call(tool="ui.screenshot", target=target)
        self.assertFalse(shot.success)
        self.assertEqual(shot.error.code, "STATE_CHANGED")

        act = await core.call(tool="ui.act", target=target, action="click",
                              expected_before="ready", expected_after="submitted", operation_id="op-win-1")
        self.assertFalse(act.success)
        self.assertEqual(act.error.code, "STATE_CHANGED")
        self.assertEqual(len(ctx.dispatches), 0)

        # Window switches mid-act so post-act readback cannot confirm -> UNKNOWN_EFFECT, no retry.
        ctx.window_changed = False
        ctx.active_target = None
        ctx.fail_mode = "post_window_switch"
        act2 = await core.call(tool="ui.act", target=target, action="click",
                               expected_before="ready", expected_after="submitted", operation_id="op-win-2")
        self.assertFalse(act2.success)
        self.assertEqual(act2.error.code, "UNKNOWN_EFFECT")
        self.assertEqual(len(ctx.dispatches), 1)

    async def test_duplicate_send_prevention_mail_and_shop(self):
        target = "mail:thread/cand-5#send"
        ctx = FakeUiContext({target: {"state": "latest:m1|open", "elements": [_el("send")]}})
        core = Core(ctx)

        first = await core.call(tool="ui.act", target=target, action="click",
                                expected_before="latest:m1|open", expected_after="sent:m1",
                                operation_id="send-cand-5")
        self.assertTrue(first.success)

        # Duplicate operation_id blocked.
        with self.assertRaises(ValueError):
            await core.call(tool="ui.act", target=target, action="click",
                            expected_before="latest:m1|open", expected_after="sent:m1",
                            operation_id="send-cand-5")

        # Even with a brand-new operation_id, pre-act check sees state is already sent:m1.
        second = await core.call(tool="ui.act", target=target, action="click",
                                 expected_before="latest:m1|open", expected_after="sent:m1",
                                 operation_id="send-cand-5-retry")
        self.assertFalse(second.success)
        self.assertEqual(second.error.code, "STATE_CHANGED")
        self.assertEqual(len(ctx.dispatches), 1)

        # Newer candidate email arrived (latest:m2|open != expected latest:m1|open) -> abort!
        target2 = "mail:thread/cand-6#send"
        ctx.records[target2] = {"state": "latest:m2|open", "elements": [_el("send")]}
        stale_thread = await core.call(tool="ui.act", target=target2, action="click",
                                       expected_before="latest:m1|open", expected_after="sent:m1",
                                       operation_id="send-cand-6")
        self.assertFalse(stale_thread.success)
        self.assertEqual(stale_thread.error.code, "STATE_CHANGED")
        self.assertEqual(len(ctx.dispatches), 1)

    async def test_guards_redaction_and_task_isolation(self):
        # 1. ctx=None -> UNAVAILABLE
        self.assertEqual((await Core(None).call(tool="ui.observe", target="current")).error.code, "UNAVAILABLE")

        # 2. Disallowed channel & real external URL & secret path & traversal shot
        ctx = FakeUiContext({"xvfb:99:w#b": {"state": "s0", "elements": [_el("b")]}}, allowed_channels={"xvfb"})
        ctx.secret_banner = "token=abc123 .gui_token"
        core = Core(ctx)

        disallowed_ch = await core.call(tool="ui.observe", target="shop:order/1#x")
        self.assertEqual(disallowed_ch.error.code, "INVALID_INPUT")

        ext_url = await core.call(tool="ui.observe", target="https://mail.google.com/mail/u/0")
        self.assertEqual(ext_url.error.code, "INVALID_INPUT")

        # Container-private IPv4 URL is permitted.
        ctx.records["http://172.17.0.2:8000/po/1#ok"] = {"state": "open", "elements": [_el("ok")]}
        ctx_local = FakeUiContext({"http://172.17.0.2:8000/po/1#ok": {"state": "open", "elements": [_el("ok")]}})
        self.assertTrue((await Core(ctx_local).call(tool="ui.observe", target="http://172.17.0.2:8000/po/1#ok")).success)

        secret_act = await core.call(tool="ui.act", target="xvfb:99:w#b", action="type",
                                     value="cat /app/.gui_token", expected_before="s0",
                                     expected_after="s1", operation_id="op-sec")
        self.assertEqual(secret_act.error.code, "INVALID_INPUT")
        self.assertEqual(len(ctx.calls), 0)

        # Redaction on observe evidence
        obs = await core.call(tool="ui.observe", target="xvfb:99:w#b")
        self.assertTrue(obs.success)
        self.assertNotIn("abc123", obs.evidence[0])
        self.assertNotIn(".gui_token", obs.evidence[0])

        # Traversal path rejected on screenshot
        ctx.bad_shot_path = "/tmp/../etc/passwd"
        bad_shot = await core.call(tool="ui.screenshot", target="xvfb:99:w#b")
        self.assertFalse(bad_shot.success)
        self.assertEqual(bad_shot.error.code, "VERIFY_FAILED")

        # Shell injection characters in act.value are safely transported as JSON
        inj = await core.call(tool="ui.act", target="xvfb:99:w#b", action="type",
                              value='hello"; touch /tmp/pwn #', expected_before="s0",
                              expected_after="s1", operation_id="op-inj")
        self.assertTrue(inj.success)
        self.assertEqual(ctx.dispatches[0]["value"], 'hello"; touch /tmp/pwn #')

        # Two tasks with separate ctx do not share operations/pending state
        ctx_a = FakeUiContext({"shop:o/1#go": {"state": "a", "elements": [_el("go")]}})
        ctx_b = FakeUiContext({"shop:o/1#go": {"state": "a", "elements": [_el("go")]}})
        req_a = Request(version="2.1", call_id="ta", timeout_ms=5000,
                        args=dict(tool="ui.act", target="shop:o/1#go", action="click",
                                  expected_before="a", expected_after="b", operation_id="same-id"))
        req_b = Request(version="2.1", call_id="tb", timeout_ms=5000,
                        args=dict(tool="ui.act", target="shop:o/1#go", action="click",
                                  expected_before="a", expected_after="b", operation_id="same-id"))
        self.assertTrue((await ui_handle(req_a, ctx_a)).success)
        self.assertTrue((await ui_handle(req_b, ctx_b)).success)


if __name__ == "__main__":
    unittest.main()
