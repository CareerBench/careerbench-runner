"""Token cost calculation."""
from __future__ import annotations

import logging
from decimal import Decimal

from careerbench_runner.llm.pricing import MODEL_PRICING

logger = logging.getLogger(__name__)

# Anthropic bills prompt-cache writes as a multiple of the model's input rate, by TTL.
CACHE_WRITE_5M_MULTIPLIER = 1.25
CACHE_WRITE_1H_MULTIPLIER = 2.0


def pricing_for(model_identifier: str) -> dict[str, float | str] | None:
    """The table row for a model; a dated identifier (``claude-haiku-4-5-20251001``) prices as its longest family key.

    None when the model has no price on file.
    """
    exact = MODEL_PRICING.get(model_identifier)
    if exact:
        return exact
    families = [key for key in MODEL_PRICING if model_identifier.startswith(key + "-")]
    if not families:
        return None
    longest_family = max(families, key=len)
    return MODEL_PRICING[longest_family]


class CostCalculator:
    """Computes USD cost from token usage and model identifier."""

    def cost_for(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        cached_tokens: int = 0,
        reasoning_tokens: int = 0,
        model_identifier: str | None = None,
        cache_write_5m_tokens: int = 0,
        cache_write_1h_tokens: int = 0,
    ) -> float:
        """
        Calculate total cost in USD.

        Args:
            prompt_tokens: Non-cached prompt tokens, cache writes excluded.
            completion_tokens: Completion tokens.
            cached_tokens: Cached prompt tokens.
            reasoning_tokens: Reasoning tokens (thinking models).
            model_identifier: Model name for pricing lookup.
            cache_write_5m_tokens: Prompt-cache writes with the 5m TTL (1.25x input).
            cache_write_1h_tokens: Prompt-cache writes with the 1h TTL (2x input).

        Returns:
            Total cost as float USD.
        """
        if not model_identifier:
            logger.warning("No model_identifier for cost calculation")
            return 0.0

        pricing = pricing_for(model_identifier)
        if not pricing:
            logger.warning("No pricing for model %s", model_identifier)
            return 0.0

        input_rate = pricing.get("input_usd_per_mtok", 0)
        prompt_cost = (prompt_tokens / 1_000_000) * input_rate
        cached_cost = (cached_tokens / 1_000_000) * pricing.get("cached_input_usd_per_mtok", 0)
        weighted_writes = (
            cache_write_5m_tokens * CACHE_WRITE_5M_MULTIPLIER
            + cache_write_1h_tokens * CACHE_WRITE_1H_MULTIPLIER
        )
        cache_write_cost = (weighted_writes / 1_000_000) * input_rate
        completion_cost = (completion_tokens / 1_000_000) * pricing.get("output_usd_per_mtok", 0)
        reasoning_cost = 0.0
        if reasoning_tokens > 0:
            rate = pricing.get("reasoning_usd_per_mtok") or pricing.get("output_usd_per_mtok", 0)
            reasoning_cost = (reasoning_tokens / 1_000_000) * rate

        return float(
            Decimal(str(prompt_cost + cached_cost + cache_write_cost + completion_cost + reasoning_cost))
        )