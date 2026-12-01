"""Model pricing table for cost calculation.

Keys are model identifiers; a dated identifier (``claude-haiku-4-5-20251001``)
prices as its family entry (see ``CostCalculator``). ``cached_input`` is the
rate for prompt-cache hits. Anthropic prompt-cache writes (eval rubrics, see
``llm.anthropic_client.user_content``) are priced in ``CostCalculator`` as a
multiple of the input rate (1.25x for the 5m TTL, 2x for 1h), so they need no
column here; OpenAI has no write premium. Anthropic rows follow the standard tier of
the model pricing page as of 2026-11-12; batch-mode judging applies its own
discount on top (``llm.batch.BATCH_PRICE_FACTOR``).
"""
from __future__ import annotations


def _anthropic(input_usd: float, cached_usd: float, output_usd: float) -> dict[str, float | str]:
    return {
        "provider": "anthropic",
        "input_usd_per_mtok": input_usd,
        "cached_input_usd_per_mtok": cached_usd,
        "output_usd_per_mtok": output_usd,
    }


MODEL_PRICING: dict[str, dict[str, float | str]] = {
    "claude-fable-5-1": _anthropic(10.00, 0.25, 50.00),
    "claude-mythos-5-1": _anthropic(10.00, 0.25, 50.00),
    "claude-fable-5": _anthropic(10.00, 1.00, 50.00),
    "claude-mythos-5": _anthropic(10.00, 1.00, 50.00),
    "claude-opus-5-5": _anthropic(4.00, 0.20, 20.00),
    "claude-sonnet-5-5": _anthropic(2.00, 0.10, 10.00),
    "claude-opus-5": _anthropic(5.00, 0.50, 25.00),
    "claude-opus-4-8": _anthropic(5.00, 0.50, 25.00),
    "claude-opus-4-7": _anthropic(5.00, 0.50, 25.00),
    "claude-opus-4-6": _anthropic(5.00, 0.50, 25.00),
    "claude-opus-4-5": _anthropic(5.00, 0.50, 25.00),
    "claude-sonnet-5": _anthropic(2.00, 0.20, 10.00),
    "claude-sonnet-4-6": _anthropic(3.00, 0.30, 15.00),
    "claude-sonnet-4-5": _anthropic(3.00, 0.30, 15.00),
    "claude-haiku-4-5": _anthropic(1.00, 0.10, 5.00),
    "gpt-6-astra": {
        "provider": "openai",
        "input_usd_per_mtok": 10.00,
        "cached_input_usd_per_mtok": 1.00,
        "output_usd_per_mtok": 50.00,
    },
    "gpt-6.1-sol": {
        "provider": "openai",
        "input_usd_per_mtok": 2.00,
        "cached_input_usd_per_mtok": 0.10,
        "output_usd_per_mtok": 10.00,
    },
    "gpt-5-mini": {
        "provider": "openai",
        "input_usd_per_mtok": 0.25,
        "cached_input_usd_per_mtok": 0.025,
        "output_usd_per_mtok": 2.00,
    },
    "gpt-5": {
        "provider": "openai",
        "input_usd_per_mtok": 1.25,
        "cached_input_usd_per_mtok": 0.125,
        "output_usd_per_mtok": 10.00,
    },
    "gpt-4.1-mini": {
        "provider": "openai",
        "input_usd_per_mtok": 0.40,
        "cached_input_usd_per_mtok": 0.10,
        "output_usd_per_mtok": 1.60,
    },
    "gpt-4o": {
        "provider": "openai",
        "input_usd_per_mtok": 2.50,
        "cached_input_usd_per_mtok": 1.25,
        "output_usd_per_mtok": 10.00,
    },
    "gemini-2.5-flash": {
        "provider": "vertexai",
        "input_usd_per_mtok": 0.30,
        "cached_input_usd_per_mtok": 0.03,
        "output_usd_per_mtok": 2.50,
    },
    "gemini-3-flash-preview": {
        "provider": "vertexai",
        "input_usd_per_mtok": 0.50,
        "cached_input_usd_per_mtok": 0.05,
        "output_usd_per_mtok": 3.00,
    },
    "gemini-3-pro-preview": {
        "provider": "vertexai",
        "input_usd_per_mtok": 2.00,
        "cached_input_usd_per_mtok": 0.20,
        "output_usd_per_mtok": 12.00,
    },
}
