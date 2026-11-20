"""OpenAI API client for persona LLM completions (Instructor for structured)."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, TypeVar

import instructor
from django.conf import settings
from openai import AsyncOpenAI
from pydantic import BaseModel

from careerbench_runner.llm.anthropic_client import THINKING_MAX_TOKENS
from careerbench_runner.llm.errors import OpenAIError
from careerbench_runner.llm.base import BaseLLMClient, prompt_cache_key
from careerbench_runner.llm.ratelimit import RateLimitGuard
from careerbench_runner.llm.retry import log_persona_retry, persona_backoff_seconds
from careerbench_runner.llm.usage import LLMUsage, usage_from_openai

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


def _openai_sdk_base_url(base_url: str) -> str:
    """Normalize host-style OPENAI_BASE_URL to the SDK's /v1 root."""
    root = base_url.rstrip("/")
    if root.endswith("/v1"):
        return root
    return f"{root}/v1"


def openai_cache_fields(prompt: str, cacheable_prefix_chars: int) -> dict[str, str]:
    """Prompt-caching hints for a Chat Completions request (sync or batch).

    OpenAI caches long prompts on its own; ``prompt_cache_key`` routes requests that
    share a rubric to the same cache, and ``prompt_cache_retention`` (only when
    OPENAI_PROMPT_CACHE_RETENTION is set) asks for a longer-lived entry.
    """
    key = prompt_cache_key(prompt, cacheable_prefix_chars)
    if not key:
        return {}
    fields = {"prompt_cache_key": key}
    retention = settings.OPENAI_PROMPT_CACHE_RETENTION
    if retention:
        fields["prompt_cache_retention"] = retention
    return fields


class OpenAIClient(BaseLLMClient):
    """Client for OpenAI chat completions.

    ``reasoning_effort`` (``low``, ``medium``, ``high``; ``none`` turns it off) is a
    judge's effort; when set, the model is called as a reasoning model.
    """

    provider = "openai"

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 60.0,
        max_retries: int | None = None,
        rate_limits: RateLimitGuard | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        super().__init__(rate_limits)
        self.api_key = api_key or settings.OPENAI_API_KEY
        self.base_url = (base_url or settings.OPENAI_BASE_URL).rstrip("/")
        self.reasoning_effort = None if reasoning_effort == "none" else reasoning_effort
        self.timeout = timeout
        self.max_retries = (
            max_retries if max_retries is not None else settings.PERSONA_MAX_RETRIES
        )
        if not self.api_key:
            raise ValueError("OPENAI_API_KEY is required")

        self._client = AsyncOpenAI(
            api_key=self.api_key,
            base_url=_openai_sdk_base_url(self.base_url),
            timeout=self.timeout,
            max_retries=0,
        )
        # Chat completions refuse function tools alongside reasoning_effort, so a reasoning
        # model gets its verdict through a JSON schema response format instead.
        mode = instructor.Mode.JSON_SCHEMA if self.reasoning_effort else instructor.Mode.TOOLS
        self._instructor = instructor.from_openai(self._client, mode=mode)

    async def aclose(self) -> None:
        await self._client.close()

    def _completion_kwargs(self, temperature: float, max_tokens: int) -> dict[str, Any]:
        """Sampling arguments of a free-text completion."""
        return {"temperature": temperature, "max_tokens": max_tokens}

    def completion_messages(
        self,
        prompt: str,
        model: str,
        cache_block_ends: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        """Chat-completions messages for a free-text persona turn.

        OpenAI caches long repeated prefixes on its own; subclasses may attach
        provider-specific cache hints (OpenRouter Claude models use content parts).
        """
        return [{"role": "user", "content": prompt}]

    async def generate_completion(
        self,
        prompt: str,
        model: str,
        temperature: float = 0.7,
        max_tokens: int = 500,
        cache_block_ends: list[int] | None = None,
    ) -> tuple[str, LLMUsage]:
        """
        Generate a completion from the persona LLM via OpenAI.

        Args:
            prompt: Full prompt text.
            model: OpenAI model identifier (e.g. gpt-4o, gpt-4o-mini).
            temperature: Sampling temperature.
            max_tokens: Max response tokens.
            cache_block_ends: Character offsets for provider cache hints; ignored
                here (OpenAI caches automatically) and used by OpenRouter Claude.

        Returns:
            Stripped response content and token usage.

        Raises:
            OpenAIError: On failure after retries, including a reply that is
                still empty or cut off at ``max_tokens`` on the last attempt.
        """
        last_error: Exception | None = None
        current_temp = temperature
        max_attempts = max(1, self.max_retries)
        messages = self.completion_messages(prompt, model, cache_block_ends)

        for attempt in range(1, max_attempts + 1):
            await self._before_attempt(model)
            try:
                response = await self._client.chat.completions.create(
                    model=model,
                    messages=messages,
                    **self._completion_kwargs(current_temp, max_tokens),
                )
                choices = response.choices or []
                if not choices:
                    raise OpenAIError("No choices in response")
                content = (choices[0].message.content or "").strip()
                usage = usage_from_openai(getattr(response, "usage", None))
                if choices[0].finish_reason == "length":
                    problem = "reply cut off at max_tokens"
                elif not content:
                    problem = "empty response"
                else:
                    return content, usage
                if attempt < max_attempts:
                    current_temp = min(1.0, current_temp + 0.1)
                    delay = persona_backoff_seconds(attempt)
                    log_persona_retry("generate_completion", attempt, max_attempts, delay, OpenAIError(problem))
                    await asyncio.sleep(delay)
                    continue
                raise OpenAIError(f"{problem} after retries")
            except OpenAIError:
                raise
            except Exception as e:
                last_error = OpenAIError(str(e))
                if attempt >= max_attempts:
                    break
                await self._backoff("generate_completion", model, attempt, max_attempts, e)

        raise last_error or OpenAIError("Failed after retries")

    def _structured_kwargs(self, temperature: float, max_tokens: int) -> dict[str, Any]:
        """Sampling arguments of a structured call.

        Reasoning models reject ``max_tokens`` and any temperature but the default, and
        their reasoning counts toward the ceiling; ``max_completion_tokens`` works on every model.
        """
        if not self.reasoning_effort:
            return {"temperature": temperature, "max_completion_tokens": max_tokens}
        return {"reasoning_effort": self.reasoning_effort, "max_completion_tokens": THINKING_MAX_TOKENS}

    def _cache_kwargs(self, prompt: str, cacheable_prefix_chars: int) -> dict[str, str]:
        """OpenAI-only caching parameters; other OpenAI-compatible APIs may reject them."""
        return openai_cache_fields(prompt, cacheable_prefix_chars)

    async def generate_structured(
        self,
        prompt: str,
        model: str,
        response_model: type[T],
        temperature: float = 0.1,
        max_tokens: int = 2000,
        cacheable_prefix_chars: int = 0,
    ) -> tuple[T, LLMUsage]:
        """Generate structured JSON via Instructor + OpenAI, with token usage.

        The prompt is sent as one string either way; OpenAI matches cached prefixes itself.
        """
        last_error: Exception | None = None
        max_attempts = max(1, self.max_retries)
        cache_kwargs = self._cache_kwargs(prompt, cacheable_prefix_chars)
        for attempt in range(1, max_attempts + 1):
            await self._before_attempt(model)
            try:
                value, completion = await self._instructor.chat.completions.create_with_completion(
                    model=model,
                    messages=[{"role": "user", "content": prompt}],
                    response_model=response_model,
                    **self._structured_kwargs(temperature, max_tokens),
                    **cache_kwargs,
                )
                return value, usage_from_openai(getattr(completion, "usage", None))
            except Exception as e:
                last_error = OpenAIError(str(e))
                if attempt >= max_attempts:
                    break
                await self._backoff("generate_structured", model, attempt, max_attempts, e)
        raise last_error or OpenAIError("Structured generation failed after retries")
