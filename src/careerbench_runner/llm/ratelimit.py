"""Shared upstream rate-limit state: one cool-down per provider and model.

A 429 from Anthropic or OpenAI is an account-wide signal. Every worker slot
calling the same model is about to get one too, and without coordination each
slot discovers that on its own, so a burst of judge calls turns into a burst of
429s and a pile of uncoordinated sleeps. Instead, the slot that saw the 429
records "hold off until T" in Redis and every caller consults that hold before
its next request. The same module counts what happened (429s received, seconds
spent holding) so ``metrics.publish`` can put it on a graph and an alarm.

Redis is the Celery broker, reached with the plain sync client: the calls are
single round trips of well under a millisecond, and the async client cannot be
shared across the fresh event loop each Celery task creates. Redis being
unreachable disables the coordination, never the LLM call.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, ClassVar

import redis
from django.conf import settings

logger = logging.getLogger(__name__)

COUNTERS_TTL_SECONDS = 24 * 3600


@dataclass(frozen=True)
class RateLimitCounts:
    hits: int = 0
    wait_seconds: float = 0.0


class RateLimitGuard:
    """Cool-down and counters for one Redis, shared by every LLM client in a process."""

    KEY_PREFIX: ClassVar[str] = "careerbench:ratelimit"
    COUNTERS_KEY: ClassVar[str] = f"{KEY_PREFIX}:counters"

    _shared: ClassVar[RateLimitGuard | None] = None

    def __init__(
        self,
        client: Any = None,
        *,
        enabled: bool | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._client = client
        self.enabled = settings.PROVIDER_SHARED_COOLDOWN if enabled is None else enabled
        self._clock = clock
        self._sleep = sleep
        self._warned = False

    @classmethod
    def shared(cls) -> RateLimitGuard:
        if cls._shared is None:
            cls._shared = cls()
        return cls._shared

    @classmethod
    def cooldown_key(cls, provider: str, model: str) -> str:
        return f"{cls.KEY_PREFIX}:hold:{provider}:{model}"

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = redis.Redis.from_url(
                settings.CELERY_BROKER_URL,
                socket_connect_timeout=1.0,
                socket_timeout=1.0,
                decode_responses=True,
            )
        return self._client

    # ── Cool-down ────────────────────────────────────────────────────────────

    def hold_until(self, provider: str, model: str) -> float | None:
        """Epoch seconds until which callers of ``provider``/``model`` should wait."""
        if not self.enabled:
            return None
        raw = self._redis(lambda r: r.get(self.cooldown_key(provider, model)))
        if not raw:
            return None
        until = float(raw)
        return until if until > self._clock() else None

    def record_hit(self, provider: str, model: str, hold_seconds: float) -> bool:
        """A 429 arrived: extend the shared hold to now + ``hold_seconds`` and count it.

        Never shortens a hold another worker set from a longer Retry-After.
        Returns whether a hold was stored. A False return (cooldown disabled,
        non-positive delay, Redis down) means the caller sleeps locally.
        """
        self._count(provider, model, hits=1)
        if not self.enabled or hold_seconds <= 0:
            return False
        until = self._clock() + hold_seconds
        key = self.cooldown_key(provider, model)

        def extend(r: Any) -> bool:
            current = r.get(key)
            if current is None or float(current) < until:
                r.set(key, repr(until), ex=max(1, math.ceil(hold_seconds)))
            return True

        if self._redis(extend) is None:
            return False
        logger.info(
            "Shared cool-down for %s/%s set to %.1fs after a rate limit", provider, model, hold_seconds
        )
        return True

    async def wait(self, provider: str, model: str) -> float:
        """Sleep while the shared hold is active; returns the seconds slept."""
        until = self.hold_until(provider, model)
        if until is None:
            return 0.0
        seconds = min(until - self._clock(), settings.PERSONA_MAX_RETRY_AFTER_SECONDS)
        if seconds <= 0:
            return 0.0
        logger.info("Holding %.1fs for %s/%s (shared cool-down)", seconds, provider, model)
        await self._sleep(seconds)
        self._count(provider, model, wait_seconds=seconds)
        return seconds

    # ── Counters ─────────────────────────────────────────────────────────────

    def drain_counters(self) -> dict[tuple[str, str], RateLimitCounts]:
        """Read and reset the counters, keyed by ``(provider, model)``."""

        def read_and_reset(r: Any) -> dict[str, str]:
            with r.pipeline(transaction=True) as pipe:
                pipe.hgetall(self.COUNTERS_KEY)
                pipe.delete(self.COUNTERS_KEY)
                fields, _ = pipe.execute()
            return fields or {}

        fields = self._redis(read_and_reset) or {}
        hits: dict[tuple[str, str], int] = {}
        waits: dict[tuple[str, str], float] = {}
        for field, value in fields.items():
            provider, model, name = str(field).rsplit("|", 2)
            if name == "hits":
                hits[(provider, model)] = int(float(value))
            elif name == "wait_seconds":
                waits[(provider, model)] = float(value)
        return {
            key: RateLimitCounts(hits=hits.get(key, 0), wait_seconds=waits.get(key, 0.0))
            for key in hits.keys() | waits.keys()
        }

    def _count(self, provider: str, model: str, *, hits: int = 0, wait_seconds: float = 0.0) -> None:
        def increment(r: Any) -> None:
            with r.pipeline(transaction=False) as pipe:
                if hits:
                    pipe.hincrby(self.COUNTERS_KEY, f"{provider}|{model}|hits", hits)
                if wait_seconds:
                    pipe.hincrbyfloat(self.COUNTERS_KEY, f"{provider}|{model}|wait_seconds", wait_seconds)
                pipe.expire(self.COUNTERS_KEY, COUNTERS_TTL_SECONDS)
                pipe.execute()

        self._redis(increment)

    def _redis(self, operation: Callable[[Any], Any]) -> Any:
        """Run one Redis operation, failing open (None) when Redis is unreachable."""
        try:
            return operation(self.client)
        except (redis.RedisError, OSError) as exc:
            if not self._warned:
                self._warned = True
                logger.warning(
                    "Shared rate-limit state unavailable (%s: %s); continuing without it",
                    exc.__class__.__name__,
                    exc,
                )
            return None
