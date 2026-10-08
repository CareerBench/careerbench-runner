"""Shared provider cool-down and 429 counters (llm/ratelimit.py)."""
from __future__ import annotations

from contextlib import contextmanager

import redis
from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, override_settings

from careerbench_runner.llm.ratelimit import RateLimitCounts, RateLimitGuard


class FakeRedis:
    """The handful of commands the guard uses, in memory."""

    def __init__(self) -> None:
        self.strings: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    def get(self, key):
        return self.strings.get(key)

    def set(self, key, value, ex=None):
        self.strings[key] = value

    def delete(self, key):
        self.strings.pop(key, None)
        self.hashes.pop(key, None)

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def hincrby(self, key, field, amount):
        h = self.hashes.setdefault(key, {})
        h[field] = str(int(float(h.get(field, "0"))) + amount)

    def hincrbyfloat(self, key, field, amount):
        h = self.hashes.setdefault(key, {})
        h[field] = repr(float(h.get(field, "0")) + amount)

    def expire(self, key, seconds):
        pass

    @contextmanager
    def pipeline(self, transaction=True):
        yield _FakePipeline(self)


class _FakePipeline:
    def __init__(self, store: FakeRedis) -> None:
        self.store = store
        self.results: list = []

    def __getattr__(self, name):
        def queue(*args, **kwargs):
            self.results.append(getattr(self.store, name)(*args, **kwargs))
            return self

        return queue

    def execute(self):
        results, self.results = self.results, []
        return results


class BrokenRedis:
    def __getattr__(self, name):
        raise redis.ConnectionError("redis is down")


class Clock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def make_guard(client=None, clock: Clock | None = None, **kwargs) -> tuple[RateLimitGuard, Clock]:
    clock = clock or Clock()
    guard = RateLimitGuard(client if client is not None else FakeRedis(), enabled=True, clock=clock, sleep=clock.sleep, **kwargs)
    return guard, clock


@override_settings(PERSONA_MAX_RETRY_AFTER_SECONDS=60.0)
class CooldownTests(SimpleTestCase):
    def test_no_hold_means_no_wait(self) -> None:
        guard, clock = make_guard()
        self.assertIsNone(guard.hold_until("anthropic", "claude-x"))
        self.assertEqual(async_to_sync(guard.wait)("anthropic", "claude-x"), 0.0)
        self.assertEqual(clock.slept, [])

    def test_hit_sets_hold_and_wait_sleeps_it_out(self) -> None:
        guard, clock = make_guard()
        self.assertTrue(guard.record_hit("anthropic", "claude-x", 3.0))
        self.assertEqual(guard.hold_until("anthropic", "claude-x"), 1_003.0)

        clock.now = 1_001.0
        self.assertAlmostEqual(async_to_sync(guard.wait)("anthropic", "claude-x"), 2.0)
        self.assertEqual(clock.slept, [2.0])
        self.assertIsNone(guard.hold_until("anthropic", "claude-x"))

    def test_hold_is_per_provider_and_model(self) -> None:
        guard, _ = make_guard()
        guard.record_hit("openai", "gpt-x", 5.0)
        self.assertIsNone(guard.hold_until("anthropic", "gpt-x"))
        self.assertIsNone(guard.hold_until("openai", "other"))
        self.assertIsNotNone(guard.hold_until("openai", "gpt-x"))

    def test_shorter_hit_never_shortens_a_longer_hold(self) -> None:
        guard, _ = make_guard()
        guard.record_hit("openai", "gpt-x", 30.0)
        guard.record_hit("openai", "gpt-x", 2.0)
        self.assertEqual(guard.hold_until("openai", "gpt-x"), 1_030.0)
        guard.record_hit("openai", "gpt-x", 45.0)
        self.assertEqual(guard.hold_until("openai", "gpt-x"), 1_045.0)

    def test_wait_is_capped_by_max_retry_after(self) -> None:
        guard, clock = make_guard()
        guard.record_hit("openai", "gpt-x", 600.0)
        with override_settings(PERSONA_MAX_RETRY_AFTER_SECONDS=10.0):
            self.assertEqual(async_to_sync(guard.wait)("openai", "gpt-x"), 10.0)
        self.assertEqual(clock.slept, [10.0])

    def test_disabled_guard_still_counts_but_never_holds(self) -> None:
        store = FakeRedis()
        clock = Clock()
        guard = RateLimitGuard(store, enabled=False, clock=clock, sleep=clock.sleep)
        self.assertFalse(guard.record_hit("anthropic", "claude-x", 3.0))
        self.assertEqual(store.strings, {})
        self.assertEqual(async_to_sync(guard.wait)("anthropic", "claude-x"), 0.0)
        self.assertEqual(guard.drain_counters()[("anthropic", "claude-x")].hits, 1)

    def test_redis_down_fails_open(self) -> None:
        guard, clock = make_guard(client=BrokenRedis())
        with self.assertLogs("careerbench_runner.llm.ratelimit", level="WARNING") as logs:
            self.assertFalse(guard.record_hit("anthropic", "claude-x", 3.0))
            self.assertEqual(async_to_sync(guard.wait)("anthropic", "claude-x"), 0.0)
            self.assertEqual(guard.drain_counters(), {})
        self.assertEqual(len(logs.records), 1, "warn once per process, not per call")
        self.assertEqual(clock.slept, [])


class CounterTests(SimpleTestCase):
    def test_drain_returns_hits_and_wait_seconds_then_resets(self) -> None:
        guard, clock = make_guard()
        guard.record_hit("anthropic", "claude-x", 4.0)
        guard.record_hit("anthropic", "claude-x", 4.0)
        guard.record_hit("openai", "gpt-x", 1.0)
        async_to_sync(guard.wait)("anthropic", "claude-x")

        counts = guard.drain_counters()
        self.assertEqual(counts[("anthropic", "claude-x")], RateLimitCounts(hits=2, wait_seconds=4.0))
        self.assertEqual(counts[("openai", "gpt-x")], RateLimitCounts(hits=1, wait_seconds=0.0))
        self.assertEqual(guard.drain_counters(), {})

    def test_model_names_may_contain_colons_and_dots(self) -> None:
        guard, _ = make_guard()
        guard.record_hit("openai", "ft:gpt-4.1:org::abc", 1.0)
        self.assertIn(("openai", "ft:gpt-4.1:org::abc"), guard.drain_counters())
