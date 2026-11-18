"""Token usage from provider responses (judge / applicability calls)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class LLMUsage:
    """Billable tokens from one structured LLM call.

    ``output_tokens`` is total billable output (Claude thinking included; OpenAI
    completion tokens including reasoning). ``reasoning_tokens`` is the OpenAI /
    OpenRouter breakdown when present; 0 for Anthropic.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    reasoning_tokens: int = 0

    def __add__(self, other: LLMUsage) -> LLMUsage:
        return LLMUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_input_tokens=self.cache_read_input_tokens + other.cache_read_input_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
        )


def usage_from_anthropic(usage: Any) -> LLMUsage:
    """Build usage from an Anthropic Messages ``usage`` object (thinking is in output_tokens)."""
    if usage is None:
        return LLMUsage()
    return LLMUsage(
        input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
        output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
        cache_read_input_tokens=int(getattr(usage, "cache_read_input_tokens", 0) or 0),
        reasoning_tokens=0,
    )


def usage_from_openai(usage: Any) -> LLMUsage:
    """Build usage from an OpenAI-style ``usage`` object or dict."""
    if usage is None:
        return LLMUsage()
    if isinstance(usage, dict):
        prompt = int(usage.get("prompt_tokens") or 0)
        details = usage.get("prompt_tokens_details") or {}
        cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
        completion = int(usage.get("completion_tokens") or 0)
        completion_details = usage.get("completion_tokens_details") or {}
        reasoning = 0
        if isinstance(completion_details, dict):
            reasoning = int(completion_details.get("reasoning_tokens") or 0)
        return LLMUsage(
            input_tokens=max(0, prompt - cached),
            output_tokens=completion,
            cache_read_input_tokens=cached,
            reasoning_tokens=reasoning,
        )
    prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
    prompt_details = getattr(usage, "prompt_tokens_details", None)
    cached = int(getattr(prompt_details, "cached_tokens", 0) or 0) if prompt_details else 0
    completion = int(getattr(usage, "completion_tokens", 0) or 0)
    completion_details = getattr(usage, "completion_tokens_details", None)
    reasoning = int(getattr(completion_details, "reasoning_tokens", 0) or 0) if completion_details else 0
    return LLMUsage(
        input_tokens=max(0, prompt - cached),
        output_tokens=completion,
        cache_read_input_tokens=cached,
        reasoning_tokens=reasoning,
    )


def usage_from_batch_dict(usage: dict[str, int] | None) -> LLMUsage:
    """Build usage from a ``BatchOutcome.usage`` dict."""
    if not usage:
        return LLMUsage()
    return LLMUsage(
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cache_read_input_tokens=int(usage.get("cache_read_input_tokens") or 0),
        reasoning_tokens=int(usage.get("reasoning_tokens") or 0),
    )


def stage_token_deltas(usage: LLMUsage) -> dict[str, int]:
    """Non-cached prompt, cache-read, completion, and reasoning counts for one stage write."""
    return {
        "prompt_tokens": usage.input_tokens,
        "cached_tokens": usage.cache_read_input_tokens,
        "completion_tokens": usage.output_tokens,
        "reasoning_tokens": usage.reasoning_tokens,
    }
