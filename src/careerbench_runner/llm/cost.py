"""Token cost calculation."""
from __future__ import annotations

import logging
from decimal import Decimal

from careerbench_runner.llm.pricing import MODEL_PRICING

logger = logging.getLogger(__name__)


class CostCalculator:
    """Computes USD cost from token usage and model identifier."""

    def cost_for(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        cached_tokens: int = 0,
        reasoning_tokens: int = 0,
        model_identifier: str | None = None,
    ) -> float:
        """
        Calculate total cost in USD.

        Args:
            prompt_tokens: Non-cached prompt tokens.
            completion_tokens: Completion tokens.
            cached_tokens: Cached prompt tokens.
            reasoning_tokens: Reasoning tokens (thinking models).
            model_identifier: Model name for pricing lookup.

        Returns:
            Total cost as float USD.
        """
        if not model_identifier:
            logger.warning("No model_identifier for cost calculation")
            return 0.0

        pricing = MODEL_PRICING.get(model_identifier) or self._family_pricing(model_identifier)
        if not pricing:
            logger.warning("No pricing for model %s", model_identifier)
            return 0.0

        prompt_cost = (prompt_tokens / 1_000_000) * pricing.get("input_usd_per_mtok", 0)
        cached_cost = (cached_tokens / 1_000_000) * pricing.get("cached_input_usd_per_mtok", 0)
        completion_cost = (completion_tokens / 1_000_000) * pricing.get("output_usd_per_mtok", 0)
        reasoning_cost = 0.0
        if reasoning_tokens > 0:
            rate = pricing.get("reasoning_usd_per_mtok") or pricing.get("output_usd_per_mtok", 0)
            reasoning_cost = (reasoning_tokens / 1_000_000) * rate

        return float(
            Decimal(str(prompt_cost + cached_cost + completion_cost + reasoning_cost))
        )

    @staticmethod
    def _family_pricing(model_identifier: str) -> dict[str, float | str] | None:
        """A dated identifier (``claude-haiku-4-5-20251001``) prices as its longest family key."""
        families = [key for key in MODEL_PRICING if model_identifier.startswith(key + "-")]
        return MODEL_PRICING[max(families, key=len)] if families else None
