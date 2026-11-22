"""Grading dollars for the Explorer, from what each EvalResult recorded.

The gate's dollars are the stored ``applicability_cost``, which prices every vote of a panel gate
on its own model. The judges' dollars are their tokens priced with ``CostCalculator`` (times
``BATCH_PRICE_FACTOR`` for a batch run): each judge row is one call on one model, so that's exact.

An eval declared as steps (``eval_definition.dag``) is the exception: its row's judge tokens
are the sum of its steps, and a step can pin a model other than the row's ``judge_model``, so
pricing them on ``judge_model`` would be wrong. Those rows use their stored ``total_cost``,
which priced each step on its own model when it ran. They have no gate, and their steps never
go through a batch, so no batch factor applies. Their tokens still count in the token totals.

Rows written before ``applicability_cost`` existed have their gate tokens priced on the gate's
first model instead, which undercounts a panel gate of mixed models. Rows written before the
cached-token columns existed counted cache reads as prompt tokens, so those price a little high.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from django.db.models import BigIntegerField, Count, Q, QuerySet, Sum
from django.db.models.fields.json import KT
from django.db.models.functions import Cast

from careerbench_runner.evals.services import split_applicability_model
from careerbench_runner.explorer.cost_estimate import format_usd
from careerbench_runner.jobs.enums import JudgeMode
from careerbench_runner.jobs.models import EvalResult, EvalRun
from careerbench_runner.llm.batch import BATCH_PRICE_FACTOR
from careerbench_runner.llm.cost import CostCalculator, pricing_for

# Gate tokens with no stored dollars: rows from before applicability_cost, or an unpriced gate model.
GATE_COST_MISSING = Q(applicability_cost=0)
DAG_ROW = Q(eval_definition__dag__isnull=False)
SINGLE_PROMPT_ROW = Q(eval_definition__dag__isnull=True)


def cache_writes(stage: str, ttl: str) -> Cast:
    """One stage's prompt-cache writes for one TTL out of ``cache_write_tokens``; NULL when absent."""
    path = KT(f"cache_write_tokens__{stage}__{ttl}")
    return Cast(path, BigIntegerField())


STAGE_SUMS = {
    "gate_cost": Sum("applicability_cost"),
    "unrecorded_gate_prompt": Sum("applicability_prompt_tokens", filter=GATE_COST_MISSING),
    "unrecorded_gate_cached": Sum("applicability_cached_tokens", filter=GATE_COST_MISSING),
    "unrecorded_gate_completion": Sum("applicability_completion_tokens", filter=GATE_COST_MISSING),
    "unrecorded_gate_write_5m": Sum(cache_writes("applicability", "5m"), filter=GATE_COST_MISSING),
    "unrecorded_gate_write_1h": Sum(cache_writes("applicability", "1h"), filter=GATE_COST_MISSING),
    "gate_prompt": Sum("applicability_prompt_tokens"),
    "gate_cached": Sum("applicability_cached_tokens"),
    "gate_completion": Sum("applicability_completion_tokens"),
    "gate_reasoning": Sum("applicability_reasoning_tokens"),
    "gate_checks": Count(
        "id", filter=Q(applicability_prompt_tokens__gt=0) | Q(applicability_cached_tokens__gt=0)
    ),
    "judge_prompt": Sum("judge_prompt_tokens"),
    "judge_cached": Sum("judge_cached_tokens"),
    "judge_completion": Sum("judge_completion_tokens"),
    "judge_reasoning": Sum("judge_reasoning_tokens"),
    "judge_calls": Count("id", filter=Q(judge_prompt_tokens__gt=0) | Q(judge_cached_tokens__gt=0)),
    "priced_judge_prompt": Sum("judge_prompt_tokens", filter=SINGLE_PROMPT_ROW),
    "priced_judge_cached": Sum("judge_cached_tokens", filter=SINGLE_PROMPT_ROW),
    "priced_judge_completion": Sum("judge_completion_tokens", filter=SINGLE_PROMPT_ROW),
    "priced_judge_write_5m": Sum(cache_writes("judge", "5m"), filter=SINGLE_PROMPT_ROW),
    "priced_judge_write_1h": Sum(cache_writes("judge", "1h"), filter=SINGLE_PROMPT_ROW),
    "dag_cost": Sum("total_cost", filter=DAG_ROW),
}


@dataclass
class GradingCost:
    """Gate and judge spend (and the tokens behind it) for a run or a slice of one."""

    gate_usd: float = 0.0
    judges_usd: float = 0.0
    gate_checks: int = 0
    judge_calls: int = 0
    gate_prompt_tokens: int = 0
    gate_cached_tokens: int = 0
    gate_completion_tokens: int = 0
    gate_reasoning_tokens: int = 0
    judge_prompt_tokens: int = 0
    judge_cached_tokens: int = 0
    judge_completion_tokens: int = 0
    judge_reasoning_tokens: int = 0
    unpriced_models: list[str] = field(default_factory=list)
    # The run started before gate and judge usage were recorded apart, so these dollars undercount.
    costs_incomplete: bool = False

    @property
    def total_usd(self) -> float:
        return self.gate_usd + self.judges_usd

    @property
    def total_label(self) -> str:
        return format_usd(self.total_usd)

    @property
    def gate_label(self) -> str:
        return format_usd(self.gate_usd)

    @property
    def judges_label(self) -> str:
        return format_usd(self.judges_usd)

    def note_unpriced(self, model: str) -> None:
        if model and model not in self.unpriced_models:
            self.unpriced_models.append(model)


def format_precise_usd(amount: float) -> str:
    """Tenths of a cent under a dollar ("$0.018"), for per-eval and per-conversation grading spend."""
    if amount <= 0:
        return "$0.00"
    if amount < 0.001:
        return "under $0.001"
    if amount < 1:
        return f"${amount:.3f}"
    return format_usd(amount)


def derive_eval_stage_cost(
    prompt_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
    model: str,
    *,
    batch: bool,
    write_5m_tokens: int = 0,
    write_1h_tokens: int = 0,
) -> float | None:
    """USD for one stage's tokens on ``model``; None when the model has no price on file.

    Reasoning tokens aren't added: providers already count thinking inside completion tokens,
    which is how ``evals.token_updates.cost_for_usage`` charged it. ``prompt_tokens`` includes
    the prompt-cache writes; the ``write_*`` counts say how many of them to price at the write
    premium (1.25x or 2x). Rows from before ``cache_write_tokens`` existed have no counts, so
    their writes price at the plain input rate, a little under what was charged.
    """
    if not model or pricing_for(model) is None:
        return None
    plain_input_tokens = prompt_tokens - write_5m_tokens - write_1h_tokens
    cost = CostCalculator().cost_for(
        prompt_tokens=plain_input_tokens,
        completion_tokens=completion_tokens,
        cached_tokens=cached_tokens,
        model_identifier=model,
        cache_write_5m_tokens=write_5m_tokens,
        cache_write_1h_tokens=write_1h_tokens,
    )
    if batch:
        return cost * BATCH_PRICE_FACTOR
    return cost


def gate_model_for(run: EvalRun, eval_content_id: uuid.UUID | str | None) -> str:
    """The model an eval's applicability gate ran on in this run (the first slot of its gate)."""
    configured = (run.gate_slots or {}).get(str(eval_content_id))
    if configured:
        return configured[0]["model_identifier"]
    _provider, model = split_applicability_model(run)
    return model


def add_stage_row(cost: GradingCost, row: dict[str, Any], run: EvalRun, batch: bool) -> None:
    """Price one ``values(...).annotate(**STAGE_SUMS)`` row into ``cost``."""
    gate_prompt = row["gate_prompt"] or 0
    gate_cached = row["gate_cached"] or 0
    gate_completion = row["gate_completion"] or 0
    judge_prompt = row["judge_prompt"] or 0
    judge_cached = row["judge_cached"] or 0
    judge_completion = row["judge_completion"] or 0

    cost.gate_prompt_tokens += gate_prompt
    cost.gate_cached_tokens += gate_cached
    cost.gate_completion_tokens += gate_completion
    cost.gate_reasoning_tokens += row["gate_reasoning"] or 0
    cost.judge_prompt_tokens += judge_prompt
    cost.judge_cached_tokens += judge_cached
    cost.judge_completion_tokens += judge_completion
    cost.judge_reasoning_tokens += row["judge_reasoning"] or 0
    cost.gate_checks += row["gate_checks"] or 0
    cost.judge_calls += row["judge_calls"] or 0

    cost.gate_usd += row["gate_cost"] or 0.0
    unrecorded_prompt = row["unrecorded_gate_prompt"] or 0
    unrecorded_cached = row["unrecorded_gate_cached"] or 0
    unrecorded_completion = row["unrecorded_gate_completion"] or 0
    if unrecorded_prompt or unrecorded_cached or unrecorded_completion:
        gate_model = gate_model_for(run, row["eval_definition__content_id"])
        gate_usd = derive_eval_stage_cost(
            unrecorded_prompt,
            unrecorded_cached,
            unrecorded_completion,
            gate_model,
            batch=batch,
            write_5m_tokens=row["unrecorded_gate_write_5m"] or 0,
            write_1h_tokens=row["unrecorded_gate_write_1h"] or 0,
        )
        if gate_usd is None:
            cost.note_unpriced(gate_model)
        else:
            cost.gate_usd += gate_usd

    cost.judges_usd += row["dag_cost"] or 0.0
    priced_prompt = row["priced_judge_prompt"] or 0
    priced_cached = row["priced_judge_cached"] or 0
    priced_completion = row["priced_judge_completion"] or 0
    if priced_prompt or priced_cached or priced_completion:
        judge_model = row["judge_model"]
        judge_usd = derive_eval_stage_cost(
            priced_prompt,
            priced_cached,
            priced_completion,
            judge_model,
            batch=batch,
            write_5m_tokens=row["priced_judge_write_5m"] or 0,
            write_1h_tokens=row["priced_judge_write_1h"] or 0,
        )
        if judge_usd is None:
            cost.note_unpriced(judge_model)
        else:
            cost.judges_usd += judge_usd


def grading_costs(
    run: EvalRun,
    results: QuerySet[EvalResult] | None = None,
    group_by: str | None = None,
) -> dict[Any, GradingCost]:
    """Derived gate and judge spend per ``group_by`` value (one ``None`` key when ungrouped).

    ``group_by`` is any EvalResult lookup that's fixed within a row, such as ``transcript_id``
    or ``eval_definition__content_id``.
    """
    if results is None:
        results = run.results.all()
    fields = ["eval_definition__content_id", "judge_model"]
    if group_by and group_by not in fields:
        fields.insert(0, group_by)
    rows = results.order_by().values(*fields).annotate(**STAGE_SUMS)
    batch = run.judge_mode == JudgeMode.BATCH

    costs: dict[Any, GradingCost] = {}
    for row in rows:
        key = row[group_by] if group_by else None
        if key not in costs:
            costs[key] = GradingCost(costs_incomplete=run.costs_incomplete)
        add_stage_row(costs[key], row, run, batch)
    return costs


def run_grading_cost(run: EvalRun, results: QuerySet[EvalResult] | None = None) -> GradingCost:
    costs = grading_costs(run, results)
    return costs.get(None, GradingCost(costs_incomplete=run.costs_incomplete))
