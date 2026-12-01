"""Django update dicts that record applicability / judge token usage on EvalResult."""
from __future__ import annotations

from typing import Literal

from django.db.models import F, JSONField
from django.db.models.expressions import RawSQL

from careerbench_runner.llm.batch import BATCH_PRICE_FACTOR
from careerbench_runner.llm.cost import CostCalculator
from careerbench_runner.llm.usage import LLMUsage, stage_token_deltas, usage_from_batch_dict

Stage = Literal["applicability", "judge"]

# Adds to the stage's counts rather than replacing them, like the F() increments beside it.
ADD_CACHE_WRITES_SQL = """
    COALESCE(cache_write_tokens, '{}'::jsonb) || jsonb_build_object(
        %s::text,
        jsonb_build_object(
            '5m', COALESCE((cache_write_tokens -> %s::text ->> '5m')::bigint, 0) + %s,
            '1h', COALESCE((cache_write_tokens -> %s::text ->> '1h')::bigint, 0) + %s
        )
    )
"""


def add_cache_writes(stage: Stage, write_5m: int, write_1h: int) -> RawSQL:
    params = (stage, stage, write_5m, stage, write_1h)
    return RawSQL(ADD_CACHE_WRITES_SQL, params, output_field=JSONField())


def cost_for_usage(usage: LLMUsage, model: str, *, batch: bool = False) -> float:
    """USD for one call, prompt-cache writes at their premium; batch applies the providers' half-price factor."""
    cost = CostCalculator().cost_for(
        prompt_tokens=usage.input_tokens,
        completion_tokens=usage.output_tokens,
        cached_tokens=usage.cache_read_input_tokens,
        model_identifier=model,
        cache_write_5m_tokens=usage.cache_write_5m_tokens,
        cache_write_1h_tokens=usage.cache_write_1h_tokens,
    )
    if batch:
        return cost * BATCH_PRICE_FACTOR
    return cost


def stage_usage_updates(usage: LLMUsage, stage: Stage, *, cost: float = 0.0) -> dict:
    """F()-increment the stage's token columns and its ``cache_write_tokens`` entry, and total_cost
    (plus applicability_cost for the gate) when ``cost`` is non-zero."""
    deltas = stage_token_deltas(usage)
    prefix = "applicability" if stage == "applicability" else "judge"
    updates = {
        f"{prefix}_prompt_tokens": F(f"{prefix}_prompt_tokens") + deltas["prompt_tokens"],
        f"{prefix}_cached_tokens": F(f"{prefix}_cached_tokens") + deltas["cached_tokens"],
        f"{prefix}_completion_tokens": F(f"{prefix}_completion_tokens") + deltas["completion_tokens"],
        f"{prefix}_reasoning_tokens": F(f"{prefix}_reasoning_tokens") + deltas["reasoning_tokens"],
    }
    if usage.cache_write_tokens > 0:
        updates["cache_write_tokens"] = add_cache_writes(
            stage, usage.cache_write_5m_tokens, usage.cache_write_1h_tokens
        )
    if not cost:
        return updates
    updates["total_cost"] = F("total_cost") + cost
    if stage == "applicability":
        updates["applicability_cost"] = F("applicability_cost") + cost
    return updates


def batch_stage_usage_updates(usage_dict: dict[str, int], model: str, stage: Stage) -> dict:
    """BatchOutcome.usage → stage column increments including batch-priced cost."""
    usage = usage_from_batch_dict(usage_dict)
    return stage_usage_updates(usage, stage, cost=cost_for_usage(usage, model, batch=True))
