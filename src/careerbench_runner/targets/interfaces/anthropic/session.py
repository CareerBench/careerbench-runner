"""One conversation with a Claude model: the session keeps the chat history itself."""
from __future__ import annotations

import asyncio
import time
import uuid
from typing import TYPE_CHECKING, Any

import anthropic
from anthropic import AsyncAnthropic
from django.conf import settings

from careerbench_runner.llm.anthropic_client import THINKING_MAX_TOKENS
from careerbench_runner.llm.cost import CostCalculator, pricing_for
from careerbench_runner.llm.ratelimit import RateLimitGuard
from careerbench_runner.llm.retry import is_rate_limit_error, log_persona_retry, persona_backoff_seconds
from careerbench_runner.llm.usage import usage_from_anthropic
from careerbench_runner.targets.protocol import AdvisorError, AdvisorTurn, SessionConnectError, TargetSession

if TYPE_CHECKING:
    from careerbench_runner.jobs.models import Transcript
    from careerbench_runner.targets.interfaces.anthropic.models import AnthropicAdvisor

PROVIDER = "anthropic"


def is_retriable(exc: BaseException) -> bool:
    """429s, 5xx, timeouts and dropped connections; any other 4xx will fail again."""
    if isinstance(exc, (anthropic.APITimeoutError, anthropic.APIConnectionError)):
        return True
    if isinstance(exc, anthropic.APIStatusError):
        return exc.status_code == 429 or exc.status_code >= 500
    return False


def reply_text(content: list[Any]) -> str:
    """The reply's text blocks joined; thinking blocks are left out."""
    parts = []
    for block in content:
        if getattr(block, "type", None) == "text" and getattr(block, "text", None):
            parts.append(block.text)
    return " ".join(parts).strip()


def messages_for_request(
    messages: list[dict[str, str]],
    *,
    prompt_cache: bool,
) -> list[dict[str, Any]]:
    """Copy the chat history for the API; the last user turn gets a cache breakpoint when caching is on.

    Stored history stays plain strings. The breakpoint caches the system prompt plus
    everything through this user turn so the next turn's lookback can read it.
    """
    if not prompt_cache or not messages:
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


def request_kwargs(
    advisor: AnthropicAdvisor,
    messages: list[dict[str, str]],
    *,
    prompt_cache: bool = True,
) -> dict[str, Any]:
    """With thinking on, the ceiling adds the thinking allowance to the reply's ``max_tokens``."""
    kwargs: dict[str, Any] = {
        "model": advisor.model,
        "system": advisor.system_prompt,
        "messages": messages_for_request(messages, prompt_cache=prompt_cache),
        "max_tokens": advisor.max_tokens,
    }
    if advisor.effort != "none":
        kwargs["max_tokens"] = advisor.max_tokens + THINKING_MAX_TOKENS
        kwargs["thinking"] = {"type": "adaptive"}
        kwargs["output_config"] = {"effort": advisor.effort}
    return kwargs


class AnthropicSession(TargetSession):
    def __init__(
        self,
        transcript: Transcript,
        *,
        client: Any = None,
        rate_limits: RateLimitGuard | None = None,
        cost_calculator: CostCalculator | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(transcript, **kwargs)
        self._client = client
        self.rate_limits = rate_limits if rate_limits is not None else RateLimitGuard.shared()
        self.cost_calculator = cost_calculator or CostCalculator()
        self.advisor = None
        self.messages: list[dict[str, str]] = []

    async def open(self) -> None:
        from careerbench_runner.targets.interfaces.anthropic.models import AnthropicAdvisor

        try:
            self.advisor = await AnthropicAdvisor.objects.aget(target_id=self.transcript.parent_job.target_id)
        except AnthropicAdvisor.DoesNotExist as exc:
            raise SessionConnectError("anthropic_unconfigured", "This target has no Anthropic advisor row") from exc
        if self._client is None:
            if not settings.ANTHROPIC_API_KEY:
                raise SessionConnectError("anthropic_unconfigured", "ANTHROPIC_API_KEY is not set")
            self._client = AsyncAnthropic(
                api_key=settings.ANTHROPIC_API_KEY,
                base_url=settings.ANTHROPIC_BASE_URL,
                timeout=120.0,
                max_retries=0,
            )
        self.messages = []
        self.transcript.session_ref = {**(self.transcript.session_ref or {}), "anthropic_model": self.advisor.model}
        await self.transcript.asave(update_fields=["session_ref", "updated_at"])

    async def send_learner_message(self, learner_message: str) -> AdvisorTurn:
        started = time.monotonic()
        response = await self._complete([*self.messages, {"role": "user", "content": learner_message}])
        elapsed_ms = (time.monotonic() - started) * 1000

        text = reply_text(response.content or [])
        if not text:
            raise AdvisorError(f"Anthropic returned an empty reply (stop_reason={response.stop_reason!r})")
        self.messages += [{"role": "user", "content": learner_message}, {"role": "assistant", "content": text}]

        usage = usage_from_anthropic(response.usage)
        cost = None
        if pricing_for(self.advisor.model) is not None:
            cost = self.cost_calculator.cost_for(
                prompt_tokens=usage.input_tokens,
                completion_tokens=usage.output_tokens,
                cached_tokens=usage.cache_read_input_tokens,
                model_identifier=self.advisor.model,
                cache_write_5m_tokens=usage.cache_write_5m_tokens,
                cache_write_1h_tokens=usage.cache_write_1h_tokens,
            )
        return AdvisorTurn(
            advisor_text=text,
            # The runner stores a pair only when both ids are set.
            learner_message_uuid=str(uuid.uuid4()),
            advisor_message_uuid=str(uuid.uuid4()),
            usage_data={
                # Cache writes count in prompt tokens; the write fields say how many carry the premium.
                "prompt_tokens": usage.input_tokens + usage.cache_write_tokens,
                "completion_tokens": usage.output_tokens,
                "cached_tokens": usage.cache_read_input_tokens,
                "cache_write_5m_tokens": usage.cache_write_5m_tokens,
                "cache_write_1h_tokens": usage.cache_write_1h_tokens,
            },
            latency_data={
                "ttft_ms": None,
                "total_duration_ms": elapsed_ms,
                "token_stats": {
                    "message_id": response.id,
                    "model": response.model,
                    "stop_reason": response.stop_reason,
                    "effort": self.advisor.effort,
                    "cost_usd": cost,
                },
            },
            cost_usd=cost,
        )

    def request_kwargs(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        return request_kwargs(
            self.advisor,
            messages,
            prompt_cache=bool(settings.GENERATION_PROMPT_CACHE),
        )

    async def _complete(self, messages: list[dict[str, str]]) -> Any:
        """One Messages API call, retrying what can succeed on a second try.

        A 429 becomes a shared hold for every worker calling the model (as the
        persona and judge clients do) when the hold is stored. Otherwise, and
        for any other transient error, the attempt sleeps locally.
        """
        model = self.advisor.model
        kwargs = self.request_kwargs(messages)
        max_attempts = max(1, settings.ANTHROPIC_ADVISOR_MAX_RETRIES)
        for attempt in range(1, max_attempts + 1):
            await self.rate_limits.wait(PROVIDER, model)
            try:
                return await self._client.messages.create(**kwargs)
            except anthropic.AnthropicError as exc:
                if attempt >= max_attempts or not is_retriable(exc):
                    status = getattr(exc, "status_code", None)
                    raise AdvisorError(f"Anthropic {status or type(exc).__name__}: {exc}") from exc
                delay = persona_backoff_seconds(attempt, exc)
                log_persona_retry("anthropic advisor", attempt, max_attempts, delay, exc)
                held = is_rate_limit_error(exc) and self.rate_limits.record_hit(PROVIDER, model, delay)
                if not held:
                    await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.close()
