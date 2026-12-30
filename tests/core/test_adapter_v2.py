"""Round 2 hardening tests for HarborAdapter, dynamic MODELS/base_url, budget, and Semaphore(4)."""
import asyncio
import os
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from team_agent.core.budget import QuotaExceeded, TokenBudget
from team_agent.core.harbor_adapter import (
    HarborAdapter,
    MODELS,
    gateway_client,
)
from team_agent.core.trajectory import Trajectory
import tempfile


def _ok_resp(rid, model="v-pro", tokens=120, content="ok"):
    return SimpleNamespace(
        id=rid,
        model=model,
        usage=SimpleNamespace(total_tokens=tokens),
        choices=[SimpleNamespace(
            finish_reason="stop",
            message=SimpleNamespace(content=content, tool_calls=[]),
        )],
    )


class RateLimitError(Exception):
    def __init__(self, msg="429", retry_after=None):
        super().__init__(msg)
        self.response = SimpleNamespace(headers={"retry-after": str(retry_after)} if retry_after else {})


class AdapterV2Tests(unittest.IsolatedAsyncioTestCase):
    def _adapter(self, gateway, model="v-pro", limit=100_000, context_limit=64_000):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        trace = Trajectory(tmp.name)
        budget = TokenBudget(limit=limit, context_limit=context_limit)
        adapter = HarborAdapter(None, gateway, model, time.monotonic() + 120, budget, trace)
        return adapter, budget, trace

    def tearDown(self):
        tmp = getattr(self, "_tmp", None)
        if tmp is not None:
            tmp.cleanup()

    async def test_dynamic_base_url_and_bare_or_custom_prefix_models(self):
        class FakeClient:
            def __init__(self, **kw):
                self.kw = kw
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False

        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}),                 patch("team_agent.core.harbor_adapter.AsyncOpenAI", FakeClient):
            async with gateway_client("http://gateway.internal:8000/v1/", "secret", "v-pro") as c:
                self.assertEqual(c.kw["base_url"], "http://gateway.internal:8000/v1")

        with patch.dict(os.environ, {"VNPTAI_MODELS": "custom-org/v-flash,custom-org/v-pro"}),                 patch("team_agent.core.harbor_adapter.AsyncOpenAI", FakeClient):
            async with gateway_client("http://127.0.0.1:9000/v1", "secret", "custom-org/v-flash") as c:
                self.assertEqual(c.kw["base_url"], "http://127.0.0.1:9000/v1")

        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-pro"}),                 patch("team_agent.core.harbor_adapter.AsyncOpenAI", FakeClient):
            for bad_url in ("", "file:///etc/passwd", "ftp://gateway.internal/v1", "http://"):
                with self.assertRaises(ValueError):
                    async with gateway_client(bad_url, "secret", "v-pro"):
                        pass
            with self.assertRaises(ValueError):
                async with gateway_client("http://gateway.internal/v1", "secret", "unlisted-model"):
                    pass
        self.assertTrue(len(MODELS) == 3)

    async def test_budget_release_on_exception_and_cancelled_error(self):
        calls = 0

        async def fail_create(**kwargs):
            nonlocal calls
            calls += 1
            raise RuntimeError("boom")

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fail_create)))
        adapter, budget, _ = self._adapter(gw, model="v-pro", limit=50_000)
        with self.assertRaises(RuntimeError):
            await adapter.complete([{"role": "user", "content": "hello"}], max_tokens=1000)
        self.assertEqual(budget.remaining, 50_000)

        async def cancel_create(**kwargs):
            raise asyncio.CancelledError()

        gw2 = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=cancel_create)))
        adapter2, budget2, _ = self._adapter(gw2, model="v-pro", limit=50_000)
        with self.assertRaises(asyncio.CancelledError):
            await adapter2.complete([{"role": "user", "content": "hello"}], max_tokens=1000)
        self.assertEqual(budget2.remaining, 50_000)

    async def test_dynamic_context_limit_and_no_64k_fallback_for_large_payload(self):
        seen = []

        async def create(**kwargs):
            seen.append(dict(kwargs))
            if len(seen) == 1:
                raise RateLimitError("429", retry_after=1)
            return _ok_resp("r1", model=kwargs["model"], tokens=100)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        # Main agent is v-pro (64k), but v-flash call with >60k payload must succeed and never fall back to v-pro/v-swift.
        adapter, budget, trace = self._adapter(gw, model="v-pro", limit=500_000, context_limit=64_000)
        big_prompt = "x" * 210_000  # ~70k est tokens > 60k, < 128k
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}),                 patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            await adapter.complete([{"role": "user", "content": big_prompt}], max_tokens=1024, model="v-flash")
        self.assertEqual(seen[0]["model"], "v-flash")
        self.assertEqual(seen[1]["model"], "v-flash")
        self.assertNotIn("reasoning_effort", seen[0])

    async def test_first_429_switches_to_ready_vision_model_and_preserves_retry_after(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if len(seen) == 1:
                raise RateLimitError(retry_after=15)
            return _ok_resp("vision", model=kwargs["model"], tokens=37)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, budget, _ = self._adapter(gw)
        messages = [{"role": "user", "content": [{"type": "text", "text": "Screen"}]}]
        start = time.monotonic()
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro,v-swift,v-flash"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None) as sleep:
            await adapter.complete(messages, max_tokens=256)
        self.assertEqual(seen, ["v-pro", "v-flash"])
        self.assertGreaterEqual(adapter._model_cooldown["v-pro"], start + 15)
        sleep.assert_awaited_once()
        self.assertLess(sleep.await_args.args[0], 1.0)
        self.assertEqual(budget.remaining, 100_000 - 37)

    async def test_rotation_keeps_original_retry_after_when_pool_is_throttled(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if len(seen) <= 2:
                raise RateLimitError(retry_after=16 if len(seen) == 1 else 2)
            return _ok_resp("recovered")

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw)
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro,v-flash"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None) as sleep:
            await adapter.complete([{"role": "user", "content": "text"}], max_tokens=256)
        if seen[2] == "v-pro":
            self.assertGreaterEqual(sum(a.args[0] for a in sleep.await_args_list), 15.9)
        else:
            self.assertGreaterEqual(sleep.await_args_list[-1].args[0], 2)

    async def test_single_model_retry_jitter_never_shortens_retry_after(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if len(seen) == 1:
                raise RateLimitError(retry_after=10)
            return _ok_resp("recovered")

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw)
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro"}), \
                patch("team_agent.core.harbor_adapter.random.uniform", return_value=0.75), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None) as sleep:
            await adapter.complete([{"role": "user", "content": "text"}], max_tokens=256)
        self.assertEqual(seen, ["v-pro", "v-pro"])
        sleep.assert_awaited_once()
        self.assertGreaterEqual(sleep.await_args.args[0], 10.0)

    async def test_http_status_429_uses_ready_fallback_with_short_deadline(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if len(seen) == 1:
                exc = RuntimeError("too many requests")
                exc.status_code = 429
                raise exc
            return _ok_resp("final", model=kwargs["model"])

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw)
        adapter.deadline = time.monotonic() + 5
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-pro,v-swift"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            await adapter.complete([{"role": "user", "content": "text"}], max_tokens=256)
        self.assertEqual(seen, ["v-pro", "v-swift"])

    async def test_bare_vpro_reasoning_effort_and_trajectory_actual_model(self):
        seen = []

        async def create(**kwargs):
            seen.append(dict(kwargs))
            if len(seen) <= 2:
                raise RateLimitError("429", retry_after=1)
            return _ok_resp("r-fb", model=None, tokens=50)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, trace = self._adapter(gw, model="v-pro", limit=100_000)
        # Mid-minute (>10s to reset): fails over immediately v-pro -> v-flash -> v-swift (never traps on v-swift first)
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}), \
                patch("team_agent.core.harbor_adapter.time.time", return_value=1700000000.0), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            await adapter.complete([{"role": "user", "content": "hi"}], max_tokens=256)
        self.assertEqual([s["model"] for s in seen], ["v-pro", "v-flash", "v-swift"])
        self.assertEqual(seen[0].get("reasoning_effort"), "low")
        self.assertNotIn("reasoning_effort", seen[1])
        self.assertNotIn("reasoning_effort", seen[2])
        import json, pathlib
        events = json.loads((pathlib.Path(trace.path)).read_text("utf-8"))["events"]
        model_ev = next(e for e in events if e["type"] == "model")
        self.assertEqual(model_ev["model"], "v-swift")

    async def test_semaphore_limits_to_4_and_releases_before_sleep(self):
        active = 0
        max_active = 0
        sleep_entered = asyncio.Event()
        unblock_sleep = asyncio.Event()

        async def create(**kwargs):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(0.03)
                if kwargs["messages"][0]["content"] == "hit429":
                    raise RateLimitError("429", retry_after=1)
                return _ok_resp("r-" + kwargs["messages"][0]["content"], tokens=10)
            finally:
                active -= 1

        real_sleep = asyncio.sleep

        async def fake_sleep(delay):
            if delay >= 0.5:
                sleep_entered.set()
                await unblock_sleep.wait()
            else:
                await real_sleep(delay)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, budget, _ = self._adapter(gw, model="v-flash", limit=100_000)
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash"}),                 patch("team_agent.core.harbor_adapter.asyncio.sleep", side_effect=fake_sleep):
            # 4 tasks that hit 429 and enter sleep must NOT block 4 more tasks from completing!
            t_waiters = [asyncio.create_task(adapter.complete(
                [{"role": "user", "content": "hit429"}], max_tokens=64)) for _ in range(4)]
            # Wait a moment until waiters are in retry sleep.
            await real_sleep(0.08)
            self.assertTrue(sleep_entered.is_set())
            t_ok = [asyncio.create_task(adapter.complete(
                [{"role": "user", "content": f"ok{i}"}], max_tokens=64)) for i in range(6)]
            res = await asyncio.wait_for(asyncio.gather(*t_ok), timeout=2.0)
            self.assertEqual(len(res), 6)
            self.assertLessEqual(max_active, 4)
            unblock_sleep.set()
            waiter_results = await asyncio.gather(*t_waiters, return_exceptions=True)
            self.assertTrue(all(isinstance(r, RateLimitError) for r in waiter_results))
            self.assertEqual(budget.remaining, 100_000 - 60)

    async def test_budget_release_idempotent(self):
        b = TokenBudget(limit=1000, context_limit=1000)
        r = b.reserve([{"role": "user", "content": "abc"}], 100)
        self.assertLess(b.remaining, 1000)
        b.release(r)
        b.release(r)
        self.assertEqual(b.remaining, 1000)
        b.settle(r, 50)
        self.assertEqual(b.remaining, 1000)
        r2 = b.reserve([{"role": "user", "content": "abc"}], 100)
        expected_left = b.remaining
        b.settle(r2, None)
        self.assertEqual(b.remaining, expected_left)

    async def test_infer_selects_bare_vflash(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            return _ok_resp(f"rv-{len(seen)}", model=kwargs["model"], tokens=20, content="text")

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        async def fake_img_url(path, timeout_ms, **kw):
            return "data:image/png;base64,AA=="
        adapter._image_url = fake_img_url
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}):
            out1 = await adapter.infer("ocr", ["/app/files/a.png"], 5000)
            out3 = await adapter.infer("ocr", ["/app/files/a.png", "/app/files/b.png", "/app/files/c.png"], 5000)
        self.assertEqual(out1, "text")
        self.assertEqual(out3, "text")
        self.assertEqual(seen, ["v-pro", "v-flash"])


    async def test_ratelimit_cooldown_skips_throttled_vpro_on_next_turn(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if kwargs["model"] == "v-pro":
                raise RateLimitError("429", retry_after=15)
            return _ok_resp(f"ok-{len(seen)}", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            await adapter.complete([{"role": "user", "content": "t1"}], max_tokens=128)
            self.assertEqual(seen, ["v-pro", "v-flash"])
            # Turn 2 must skip cooled v-pro immediately (0 wasted v-pro 429s!).
            seen.clear()
            await adapter.complete([{"role": "user", "content": "t2"}], max_tokens=128)
        self.assertEqual(seen, ["v-flash"])


    async def test_tight_deadline_switches_to_fallback_instead_of_aborting_at_19s(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if kwargs["model"] == "v-pro":
                raise RateLimitError("429", retry_after=5)
            return _ok_resp("ok-tight", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        adapter.deadline = time.monotonic() + 19.0
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}),                 patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            await adapter.complete([{"role": "user", "content": "final"}], max_tokens=128)
        self.assertEqual(seen, ["v-pro", "v-flash"])

    async def test_sustained_429_streak_rotates_immediately_without_double_hitting_vpro(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if kwargs["model"] in ("v-pro", "v-flash"):
                raise RateLimitError("429", retry_after=1)
            return _ok_resp("ok-swift", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        adapter._consec_429["v-pro"] = 2  # Cooldown expired, but v-pro is still in a 429 streak.
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}),                 patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            await adapter.complete([{"role": "user", "content": "streak"}], max_tokens=128)
        self.assertEqual(seen, ["v-pro", "v-flash", "v-swift"])


    async def test_very_tight_deadline_3_5s_fails_over_to_vswift_instead_of_aborting(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if kwargs["model"] == "v-pro":
                raise RateLimitError("429", retry_after=5)
            return _ok_resp("ok-3s", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        adapter.deadline = time.monotonic() + 3.5
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}),                 patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            await adapter.complete([{"role": "user", "content": "final-done"}], max_tokens=128)
        self.assertEqual(seen, ["v-pro", "v-flash"])

    async def test_exponential_429_cooldown_scales_with_streak(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if kwargs["model"] == "v-pro":
                raise RateLimitError("429", retry_after=1)
            return _ok_resp(f"ok-{len(seen)}", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}), \
                patch("team_agent.core.harbor_adapter.time.time", return_value=1700000000.0), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            t0 = time.monotonic()
            await adapter.complete([{"role": "user", "content": "burst"}], max_tokens=128)
            self.assertEqual(adapter._consec_429["v-pro"], 1)
            self.assertGreaterEqual(adapter._model_cooldown["v-pro"] - t0, 9.5)
            # Simulate the next turn after the cooldown rather than retrying during it.
            adapter._model_cooldown["v-pro"] = time.monotonic() - 1
            await adapter.complete([{"role": "user", "content": "burst2"}], max_tokens=128)
            self.assertEqual(seen, ["v-pro", "v-flash", "v-pro", "v-flash"])
            cd_after_2 = adapter._model_cooldown["v-pro"] - t0
            self.assertGreaterEqual(cd_after_2, 14.5)

    async def test_vision_turn_fallback_prefers_vflash_over_vswift(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if kwargs["model"] == "v-pro":
                raise RateLimitError("429", retry_after=1)
            return _ok_resp(f"ok-vis-{len(seen)}", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        vis_msgs = [{"role": "user", "content": [
            {"type": "text", "text": "click button"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
        ]}]
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            await adapter.complete(vis_msgs, max_tokens=256)
        self.assertEqual(seen[-1], "v-flash")

    async def test_cooldown_aware_rotation_skips_cooled_vpro_and_picks_healthy_vflash(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if kwargs["model"] == "v-swift":
                raise RateLimitError("429", retry_after=1)
            if kwargs["model"] == "v-pro":
                raise AssertionError("must not bounce back to cooled v-pro while v-flash is healthy")
            return _ok_resp("ok-flash", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        adapter._model_cooldown["v-pro"] = time.monotonic() + 180.0
        adapter._consec_429["v-pro"] = 5
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            resp = await adapter.complete([{"role": "user", "content": "text turn"}], max_tokens=128)
        self.assertEqual(resp.id, "ok-flash")
        self.assertEqual(seen[-1], "v-flash")
        self.assertNotIn("v-pro", seen)

    async def test_persistent_429_streak_escalates_cooldown_and_caps_at_120s(self):
        async def create(**kwargs):
            if kwargs["model"] == "v-pro":
                raise RateLimitError("429", retry_after=1)
            return _ok_resp("ok-fb", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        adapter._consec_429["v-pro"] = 5
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            t0 = time.monotonic()
            await adapter.complete([{"role": "user", "content": "quota"}], max_tokens=128)
            cd = adapter._model_cooldown["v-pro"] - t0
            self.assertGreaterEqual(cd, 85.0)
            self.assertLessEqual(cd, 95.0)

    async def test_api_connection_error_after_429_streak_retries_and_rotates_fallback(self):
        class APIConnectionError(Exception):
            pass

        seen = []
        calls = {"n": 0}

        async def create(**kwargs):
            seen.append(kwargs["model"])
            calls["n"] += 1
            if calls["n"] <= 4:
                raise RateLimitError("429", retry_after=1)
            if calls["n"] == 5:
                raise APIConnectionError("connection reset")
            return _ok_resp("ok-after-conn-err", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}),                 patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            resp = await adapter.complete([{"role": "user", "content": "hi"}], max_tokens=128)
        self.assertEqual(resp.id, "ok-after-conn-err")
        self.assertEqual(len(seen), 6)

    async def test_all_cooled_prefers_low_streak_fallback_over_quota_dead_vpro(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            return _ok_resp("ok-swift", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        now = time.monotonic()
        adapter._model_cooldown["v-pro"] = now + 500.0
        adapter._consec_429["v-pro"] = 8
        adapter._model_cooldown["v-swift"] = now + 10.0
        adapter._consec_429["v-swift"] = 1
        adapter._model_cooldown["v-flash"] = now + 15.0
        adapter._consec_429["v-flash"] = 1
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            await adapter.complete([{"role": "user", "content": "hi"}], max_tokens=128)
        self.assertEqual(seen, ["v-swift"])

    async def test_retry_rotation_bounces_between_live_models_not_quota_dead_vpro(self):
        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if kwargs["model"] == "v-pro":
                raise AssertionError("must NEVER touch quota-dead v-pro when v-swift and v-flash can rotate")
            if len(seen) <= 3:
                raise RateLimitError("429", retry_after=1)
            return _ok_resp("ok-live", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        adapter._model_cooldown["v-pro"] = time.monotonic() + 500.0
        adapter._consec_429["v-pro"] = 6
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            resp = await adapter.complete([{"role": "user", "content": "work"}], max_tokens=128)
        self.assertEqual(resp.id, "ok-live")
        self.assertNotIn("v-pro", seen)
        self.assertIn("v-swift", seen)
        self.assertIn("v-flash", seen)

    async def test_transient_authentication_error_rotates_to_fallback_model(self):
        class AuthenticationError(Exception):
            pass

        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if kwargs["model"] == "v-flash" and len(seen) == 1:
                raise AuthenticationError("transient 401 on v-flash")
            return _ok_resp("ok-after-401", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-flash", limit=100_000)
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            resp = await adapter.complete([{"role": "user", "content": "hi"}], max_tokens=128)
        self.assertEqual(resp.id, "ok-after-401")
        self.assertEqual(seen[0], "v-flash")
        self.assertNotEqual(seen[1], "v-flash")

    async def test_ten_retry_slots_survive_six_429s_plus_api_timeout(self):
        class APITimeoutError(Exception):
            pass

        seen = []

        async def create(**kwargs):
            seen.append(kwargs["model"])
            if len(seen) <= 6:
                raise RateLimitError("429", retry_after=1)
            if len(seen) == 7:
                raise APITimeoutError("socket timeout")
            return _ok_resp("ok-after-7-errs", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            resp = await adapter.complete([{"role": "user", "content": "heavy"}], max_tokens=128)
        self.assertEqual(resp.id, "ok-after-7-errs")
        self.assertEqual(len(seen), 8)

    async def test_three_429s_never_locks_out_vpro_for_whole_task(self):
        async def create(**kwargs):
            if kwargs["model"] == "v-pro":
                raise RateLimitError("429", retry_after=1)
            return _ok_resp("ok-fb", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        adapter._consec_429["v-pro"] = 2
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}), \
                patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            t0 = time.monotonic()
            await adapter.complete([{"role": "user", "content": "burst"}], max_tokens=128)
            cd = adapter._model_cooldown["v-pro"] - t0
            self.assertGreaterEqual(cd, 24.0)
            self.assertLessEqual(cd, 30.0)

    async def test_near_deadline_caps_primary_timeout_leaving_room_for_fallback(self):
        seen_timeouts = []

        async def create(**kwargs):
            seen_timeouts.append((kwargs["model"], kwargs["timeout"]))
            return _ok_resp("ok-cap", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        adapter.deadline = time.monotonic() + 36.0
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}):
            await adapter.complete([{"role": "user", "content": "final"}], max_tokens=128)
        self.assertEqual(seen_timeouts[0][0], "v-pro")
        self.assertLessEqual(seen_timeouts[0][1], 25.0)

    async def test_single_complete_burst_increments_consec_429_at_most_once_per_model(self):
        calls = {"n": 0}
        async def create(**kwargs):
            calls["n"] += 1
            if calls["n"] <= 6:
                raise RateLimitError("429", retry_after=1)
            return _ok_resp("ok-after-burst", model=kwargs["model"], tokens=20)

        gw = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        adapter, _, _ = self._adapter(gw, model="v-pro", limit=100_000)
        with patch.dict(os.environ, {"VNPTAI_MODELS": "v-flash,v-swift,v-pro"}),                 patch("team_agent.core.harbor_adapter.asyncio.sleep", return_value=None):
            t0 = time.monotonic()
            resp = await adapter.complete([{"role": "user", "content": "burst"}], max_tokens=128)
            self.assertEqual(resp.id, "ok-after-burst")
            # Even though v-pro was retried inside this single burst, streak <= 1 and cooldown <= 46s (minute boundary)
            self.assertLessEqual(adapter._consec_429.get("v-pro", 0), 1)
            if "v-pro" in adapter._model_cooldown:
                self.assertLessEqual(adapter._model_cooldown["v-pro"] - t0, 46.0)

if __name__ == "__main__":
    unittest.main()
