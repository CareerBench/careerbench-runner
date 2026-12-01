"""Abstract base class for persona / judge LLM clients."""
from __future__ import annotations

import asyncio
import hashlib
from abc import ABC, abstractmethod
from typing import ClassVar, TypeVar

from pydantic import BaseModel

from careerbench_runner.llm.ratelimit import RateLimitGuard
from careerbench_runner.llm.retry import is_rate_limit_error, log_persona_retry, persona_backoff_seconds
from careerbench_runner.llm.usage import LLMUsage

T = TypeVar("T", bound=BaseModel)


def prompt_cache_key(prompt: str, cacheable_prefix_chars: int) -> str:
    """A short, stable id of the prompt's cacheable prefix ("" when there is none).

    Requests with the same rubric share it, whatever their transcript.
    """
    if cacheable_prefix_chars <= 0:
        return ""
    prefix = prompt[:cacheable_prefix_chars].encode("utf-8")
    digest = hashlib.sha256(prefix).hexdigest()
    return f"cb-{digest[:32]}"


class BaseLLMClient(ABC):
    """Interface for LLM completion providers.

    Subclasses set ``provider`` (the name the judge panel, the config and the
    rate-limit metrics use) and share the retry pacing below: every attempt
    first waits out the provider's shared cool-down, and a 429 extends that
    cool-down for every worker instead of sleeping in one. When the hold is
    not stored, the attempt sleeps locally.
    """

    provider: ClassVar[str] = ""

    def __init__(self, rate_limits: RateLimitGuard | None = None) -> None:
        self.rate_limits = rate_limits if rate_limits is not None else RateLimitGuard.shared()

    @abstractmethod
    async def generate_completion(
        self,
        prompt: str,
        model: str,
        temperature: float = 0.7,
        max_tokens: int = 500,
        cache_block_ends: list[int] | None = None,
    ) -> tuple[str, LLMUsage]:
        """Generate a free-text completion, plus token usage.

        ``cache_block_ends`` are character offsets into ``prompt`` that split it into
        cacheable content blocks; the breakpoint sits on the last offset. ``None`` or
        an empty list sends the prompt with no cache hints. The prompt text itself is
        never changed.
        """

    @abstractmethod
    async def generate_structured(
        self,
        prompt: str,
        model: str,
        response_model: type[T],
        temperature: float = 0.1,
        max_tokens: int = 2000,
        cacheable_prefix_chars: int = 0,
    ) -> tuple[T, LLMUsage]:
        """Generate a response validated against a Pydantic model, plus token usage.

        ``prompt[:cacheable_prefix_chars]`` is the part shared by many calls (an eval's
        rubric); providers that support prompt caching mark it cacheable. 0 sends no
        cache hints. The prompt text itself is never changed.
        """

    async def aclose(self) -> None:
        """Release the provider connection pool before the event loop that owns it ends.

        Persona and judge calls run under short-lived loops (``asyncio.run`` per
        transcript, ``async_to_sync`` per judge pair); an unclosed pool is torn
        down by the garbage collector on a closed loop and logs a traceback.
        """

    async def _before_attempt(self, model: str) -> None:
        await self.rate_limits.wait(self.provider, model)

    async def _backoff(
        self,
        operation: str,
        model: str,
        attempt: int,
        max_attempts: int,
        exc: BaseException,
    ) -> None:
        """Pause before the next attempt.

        A rate limit becomes a shared hold (the next attempt waits it out in
        ``_before_attempt``, together with every other caller of the model).
        Any other error, and a rate limit whose hold was not stored, sleeps
        locally with the usual backoff.
        """
        delay = persona_backoff_seconds(attempt, exc)
        log_persona_retry(operation, attempt, max_attempts, delay, exc)
        held = is_rate_limit_error(exc) and self.rate_limits.record_hit(self.provider, model, delay)
        if not held:
            await asyncio.sleep(delay)
