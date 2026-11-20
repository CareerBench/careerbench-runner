"""Token usage from provider responses (judge / applicability calls)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


CacheWriteStore = dict[str, dict[str, int]]


@dataclass(frozen=True)
class LLMUsage:
    """Billable tokens from one structured LLM call.

    ``output_tokens`` is total billable output (Claude thinking included; OpenAI
    completion tokens including reasoning). ``reasoning_tokens`` is the OpenAI /
    OpenRouter breakdown when present; 0 for Anthropic.

    ``input_tokens`` excludes cache reads and cache writes. The cache-write fields
    are Anthropic prompt-cache writes by TTL, billed above the input rate (OpenAI
    has no write premium, so they stay 0 there).
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    reasoning_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0

    @property
    def cache_write_tokens(self) -> int:
        return self.cache_write_5m_tokens + self.cache_write_1h_tokens

    def __add__(self, other: LLMUsage) -> LLMUsage:
        return LLMUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_input_tokens=self.cache_read_input_tokens + other.cache_read_input_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            cache_write_5m_tokens=self.cache_write_5m_tokens + other.cache_write_5m_tokens,
            cache_write_1h_tokens=self.cache_write_1h_tokens + other.cache_write_1h_tokens,
        )


def anthropic_cache_writes(usage: Any) -> tuple[int, int]:
    """``(5m, 1h)`` cache-write tokens of an Anthropic ``usage`` object.

    Without the per-TTL ``cache_creation`` breakdown, the total
    ``cache_creation_input_tokens`` counts as 5m writes (the default TTL).
    """
    total = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
    breakdown = getattr(usage, "cache_creation", None)
    if breakdown is None:
        return total, 0
    write_5m = int(getattr(breakdown, "ephemeral_5m_input_tokens", 0) or 0)
    write_1h = int(getattr(breakdown, "ephemeral_1h_input_tokens", 0) or 0)
    if write_5m + write_1h == 0:
        return total, 0
    return write_5m, write_1h


def usage_from_anthropic(usage: Any) -> LLMUsage:
    """Build usage from an Anthropic Messages ``usage`` object (thinking is in output_tokens)."""
    if usage is None:
        return LLMUsage()
    write_5m, write_1h = anthropic_cache_writes(usage)
    return LLMUsage(
        input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
        output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
        cache_read_input_tokens=int(getattr(usage, "cache_read_input_tokens", 0) or 0),
        reasoning_tokens=0,
        cache_write_5m_tokens=write_5m,
        cache_write_1h_tokens=write_1h,
    )


def openai_cache_write_tokens(prompt_details: Any) -> int:
    """OpenRouter/Anthropic-compatible ``cache_write_tokens`` when present; else 0."""
    if prompt_details is None:
        return 0
    if isinstance(prompt_details, dict):
        return int(prompt_details.get("cache_write_tokens") or 0)
    return int(getattr(prompt_details, "cache_write_tokens", 0) or 0)


def usage_from_openai(usage: Any) -> LLMUsage:
    """Build usage from an OpenAI-style ``usage`` object or dict.

    When ``prompt_tokens_details.cache_write_tokens`` is present (OpenRouter Claude),
    those tokens are excluded from ``input_tokens`` and recorded as 5m writes so the
    same ``input + writes`` convention as Anthropic applies.
    """
    if usage is None:
        return LLMUsage()
    if isinstance(usage, dict):
        prompt = int(usage.get("prompt_tokens") or 0)
        details = usage.get("prompt_tokens_details") or {}
        cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
        write = openai_cache_write_tokens(details)
        completion = int(usage.get("completion_tokens") or 0)
        completion_details = usage.get("completion_tokens_details") or {}
        reasoning = 0
        if isinstance(completion_details, dict):
            reasoning = int(completion_details.get("reasoning_tokens") or 0)
        return LLMUsage(
            input_tokens=max(0, prompt - cached - write),
            output_tokens=completion,
            cache_read_input_tokens=cached,
            reasoning_tokens=reasoning,
            cache_write_5m_tokens=write,
        )
    prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
    prompt_details = getattr(usage, "prompt_tokens_details", None)
    cached = int(getattr(prompt_details, "cached_tokens", 0) or 0) if prompt_details else 0
    write = openai_cache_write_tokens(prompt_details)
    completion = int(getattr(usage, "completion_tokens", 0) or 0)
    completion_details = getattr(usage, "completion_tokens_details", None)
    reasoning = int(getattr(completion_details, "reasoning_tokens", 0) or 0) if completion_details else 0
    return LLMUsage(
        input_tokens=max(0, prompt - cached - write),
        output_tokens=completion,
        cache_read_input_tokens=cached,
        reasoning_tokens=reasoning,
        cache_write_5m_tokens=write,
    )


def add_cache_write_counts(
    store: CacheWriteStore,
    stage: str,
    write_5m: int,
    write_1h: int,
) -> CacheWriteStore:
    """Add one call's prompt-cache writes into ``store[stage]`` by TTL; returns a new dict."""
    if write_5m <= 0 and write_1h <= 0:
        return store
    stage_counts = dict(store.get(stage) or {})
    if write_5m > 0:
        stage_counts["5m"] = int(stage_counts.get("5m") or 0) + write_5m
    if write_1h > 0:
        stage_counts["1h"] = int(stage_counts.get("1h") or 0) + write_1h
    return {**store, stage: stage_counts}


def usage_from_batch_dict(usage: dict[str, int] | None) -> LLMUsage:
    """Build usage from a ``BatchOutcome.usage`` dict."""
    if not usage:
        return LLMUsage()
    return LLMUsage(
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cache_read_input_tokens=int(usage.get("cache_read_input_tokens") or 0),
        reasoning_tokens=int(usage.get("reasoning_tokens") or 0),
        cache_write_5m_tokens=int(usage.get("cache_write_5m_tokens") or 0),
        cache_write_1h_tokens=int(usage.get("cache_write_1h_tokens") or 0),
    )


def stage_token_deltas(usage: LLMUsage) -> dict[str, int]:
    """Non-cached prompt, cache-read, completion, and reasoning counts for one stage write.

    Cache writes are prompt tokens that were not read from a cache, so they count in
    ``prompt_tokens``; ``EvalResult.cache_write_tokens`` records how many of them were
    writes so their premium can be re-derived.
    """
    return {
        "prompt_tokens": usage.input_tokens + usage.cache_write_tokens,
        "cached_tokens": usage.cache_read_input_tokens,
        "completion_tokens": usage.output_tokens,
        "reasoning_tokens": usage.reasoning_tokens,
    }
