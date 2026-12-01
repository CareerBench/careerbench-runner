"""One conversation with an OpenRouter model: the session keeps the chat history itself."""
from __future__ import annotations

import asyncio
import time
import uuid
from typing import TYPE_CHECKING, Any

import openai
from django.conf import settings
from openai import AsyncOpenAI

from careerbench_runner.llm.ratelimit import RateLimitGuard
from careerbench_runner.llm.retry import is_rate_limit_error, log_persona_retry, persona_backoff_seconds
from careerbench_runner.llm.usage import openai_cache_write_tokens
from careerbench_runner.targets.protocol import AdvisorError, AdvisorTurn, SessionConnectError, TargetSession

if TYPE_CHECKING:
    from careerbench_runner.jobs.models import Transcript

PROVIDER = "openrouter"


def messages_for_request(
    messages: list[dict[str, Any]],
    *,
    model: str,
    prompt_cache: bool,
) -> list[dict[str, Any]]:
    """Copy the chat history for the API; Claude models get a cache breakpoint on the last user turn."""
    if not prompt_cache or not model.startswith("anthropic/") or not messages:
        return list(messages)
    outgoing: list[dict[str, Any]] = [dict(message) for message in messages]
    last = outgoing[-1]
    if last.get("role") != "user":
        return outgoing
    text = last.get("content") or ""
    if not isinstance(text, str) or not text.strip():
        return outgoing
    last["content"] = [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]
    return outgoing


def is_retriable(exc: BaseException) -> bool:
    """429s, 5xx, timeouts and dropped connections; any other 4xx will fail again."""
    if isinstance(exc, (openai.APITimeoutError, openai.APIConnectionError)):
        return True
    if isinstance(exc, openai.APIStatusError):
        return exc.status_code == 429 or exc.status_code >= 500
    return False


def reply_cost(usage: Any) -> float | None:
    """What the reply cost in USD: OpenRouter's charge, plus the provider's own bill on a BYOK key.

    With a bring-your-own-key account ``usage.cost`` is only OpenRouter's fee
    (often 0) and the inference itself is billed to your provider account, as
    ``cost_details.upstream_inference_cost``.
    """
    cost = getattr(usage, "cost", None)
    if cost is None:
        return None
    total = float(cost)
    if getattr(usage, "is_byok", False):
        details = getattr(usage, "cost_details", None) or {}
        # An extra field the SDK does not model: a plain dict.
        total += float(details.get("upstream_inference_cost") or 0.0)
    return total


class OpenRouterSession(TargetSession):
    def __init__(
        self,
        transcript: Transcript,
        *,
        client: Any = None,
        rate_limits: RateLimitGuard | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(transcript, **kwargs)
        self._client = client
        self.rate_limits = rate_limits if rate_limits is not None else RateLimitGuard.shared()
        self.advisor = None
        self.messages: list[dict[str, str]] = []

    async def open(self) -> None:
        from careerbench_runner.targets.interfaces.openrouter.models import OpenRouterAdvisor

        try:
            self.advisor = await OpenRouterAdvisor.objects.aget(target_id=self.transcript.parent_job.target_id)
        except OpenRouterAdvisor.DoesNotExist as exc:
            raise SessionConnectError("openrouter_unconfigured", "This target has no OpenRouter advisor row") from exc
        if self._client is None:
            if not settings.OPENROUTER_API_KEY:
                raise SessionConnectError("openrouter_unconfigured", "OPENROUTER_API_KEY is not set")
            self._client = AsyncOpenAI(
                api_key=settings.OPENROUTER_API_KEY,
                base_url=settings.OPENROUTER_BASE_URL,
                timeout=120.0,
                max_retries=0,
            )
        self.messages = [{"role": "system", "content": self.advisor.system_prompt}]
        self.transcript.session_ref = {**(self.transcript.session_ref or {}), "openrouter_model": self.advisor.model}
        await self.transcript.asave(update_fields=["session_ref", "updated_at"])

    async def send_learner_message(self, learner_message: str) -> AdvisorTurn:
        started = time.monotonic()
        response = await self._complete([*self.messages, {"role": "user", "content": learner_message}])
        elapsed_ms = (time.monotonic() - started) * 1000

        choice = (response.choices or [None])[0]
        if choice is None or choice.finish_reason == "error":
            raise AdvisorError(f"OpenRouter returned no usable choice (finish_reason={getattr(choice, 'finish_reason', None)!r})")
        text = (choice.message.content or "").strip()
        if not text:
            raise AdvisorError(f"OpenRouter returned an empty reply (finish_reason={choice.finish_reason!r})")
        self.messages += [{"role": "user", "content": learner_message}, {"role": "assistant", "content": text}]

        usage = response.usage
        prompt_details = getattr(usage, "prompt_tokens_details", None)
        completion_details = getattr(usage, "completion_tokens_details", None)
        cached_tokens = getattr(prompt_details, "cached_tokens", 0) or 0
        # OpenRouter Claude may report writes; cost already comes from usage.cost (premium included).
        cache_write_tokens = openai_cache_write_tokens(prompt_details)
        cost = reply_cost(usage)
        return AdvisorTurn(
            advisor_text=text,
            # The runner stores a pair only when both ids are set.
            learner_message_uuid=str(uuid.uuid4()),
            advisor_message_uuid=str(uuid.uuid4()),
            usage_data={
                "prompt_tokens": getattr(usage, "prompt_tokens", 0) or 0,
                "completion_tokens": getattr(usage, "completion_tokens", 0) or 0,
                "cached_tokens": cached_tokens,
                "cache_write_5m_tokens": cache_write_tokens,
                "cache_write_1h_tokens": 0,
            },
            latency_data={
                "ttft_ms": None,
                "total_duration_ms": elapsed_ms,
                "token_stats": {
                    "generation_id": response.id,
                    "model": response.model,
                    "provider": getattr(response, "provider", None),
                    "finish_reason": choice.finish_reason,
                    "reasoning_tokens": getattr(completion_details, "reasoning_tokens", 0) or 0,
                    "is_byok": bool(getattr(usage, "is_byok", False)),
                    "cost_usd": cost,
                },
            },
            cost_usd=cost,
        )

    async def _complete(self, messages: list[dict[str, str]]) -> Any:
        """One chat completion, retrying what can succeed on a second try.

        A 429 becomes a shared hold for every worker calling the model (as the
        persona and judge clients do) when the hold is stored. Otherwise, and
        for any other transient error, the attempt sleeps locally.
        """
        model = self.advisor.model
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages_for_request(
                messages,
                model=model,
                prompt_cache=bool(settings.GENERATION_PROMPT_CACHE),
            ),
        }
        if self.advisor.temperature is not None:
            kwargs["temperature"] = self.advisor.temperature
        if self.advisor.max_tokens is not None:
            kwargs["max_tokens"] = self.advisor.max_tokens
        max_attempts = max(1, settings.OPENROUTER_MAX_RETRIES)
        for attempt in range(1, max_attempts + 1):
            await self.rate_limits.wait(PROVIDER, model)
            try:
                return await self._client.chat.completions.create(**kwargs)
            except openai.OpenAIError as exc:
                if attempt >= max_attempts or not is_retriable(exc):
                    status = getattr(exc, "status_code", None)
                    raise AdvisorError(f"OpenRouter {status or type(exc).__name__}: {exc}") from exc
                delay = persona_backoff_seconds(attempt, exc)
                log_persona_retry("openrouter advisor", attempt, max_attempts, delay, exc)
                held = is_rate_limit_error(exc) and self.rate_limits.record_hit(PROVIDER, model, delay)
                if not held:
                    await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.close()
