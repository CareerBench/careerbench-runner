"""Back-of-envelope dollar estimates for the cost reviews.

The token counts below are rough averages, not measurements of the dataset at hand, so
the estimates only say what order of magnitude to expect. Prices come from
``llm.pricing.MODEL_PRICING``; a model missing from it can't be estimated.
"""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings

from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.evals.judges import eval_judge_slots
from careerbench_runner.evals.executor import default_applicability_provider
from careerbench_runner.llm.batch import BATCH_PRICE_FACTOR, is_batched
from careerbench_runner.llm.cost import pricing_for

# A finished conversation, both sides; it is injected into every applicability and judge prompt.
TRANSCRIPT_TOKENS = 1600
APPLICABILITY_BODY_TOKENS = 400
APPLICABILITY_OUTPUT_TOKENS = 300
JUDGE_BODY_TOKENS = 500
# Without thinking: a judge with an effort setting also bills its thinking tokens as output.
JUDGE_OUTPUT_TOKENS = 400
# Summed over every learner turn of one conversation, since each turn resends the persona prompt and the history.
PERSONA_INPUT_TOKENS_PER_CONVERSATION = 14500
PERSONA_OUTPUT_TOKENS_PER_CONVERSATION = 240
# Share of gated pairs whose applicability check says the eval applies; the rest are never judged.
APPLICABLE_RATE = 0.55


def call_cost(model_identifier: str, input_tokens: int, output_tokens: int) -> float | None:
    """USD for one call at the standard rate; None when the model has no price on file."""
    pricing = pricing_for(model_identifier)
    if pricing is None:
        return None
    input_cost = input_tokens / 1_000_000 * pricing.get("input_usd_per_mtok", 0)
    output_cost = output_tokens / 1_000_000 * pricing.get("output_usd_per_mtok", 0)
    return input_cost + output_cost


@dataclass
class EvalRunEstimate:
    applicability_usd: float = 0.0
    judges_usd: float = 0.0
    has_applicability: bool = False
    has_thinking_judges: bool = False
    batch: bool = False
    unpriced_models: list[str] = field(default_factory=list)

    @property
    def total_usd(self) -> float:
        return self.applicability_usd + self.judges_usd

    @property
    def is_priced(self) -> bool:
        """False when every call is on a model without a price, so the total says nothing."""
        return self.total_usd > 0 or not self.unpriced_models

    def note_unpriced(self, model_identifier: str) -> None:
        if model_identifier not in self.unpriced_models:
            self.unpriced_models.append(model_identifier)


def estimate_eval_run(
    conversations: int,
    evals: list[EvalDefinition],
    judge_source: str,
    panel: list[dict[str, Any]],
    batch_providers: Collection[str] = (),
) -> EvalRunEstimate:
    """Applicability and judge spend for scoring ``conversations`` against ``evals``.

    Only evals with an applicability body are gated; the others judge every pair.
    Calls on a provider in ``batch_providers`` get the batch discount; empty: a sync run.
    """
    def factor(provider: str) -> float:
        return BATCH_PRICE_FACTOR if batch_providers and is_batched(provider, list(batch_providers)) else 1.0

    applicability_factor = factor(default_applicability_provider())
    estimate = EvalRunEstimate(batch=bool(batch_providers))
    applicability_input = TRANSCRIPT_TOKENS + APPLICABILITY_BODY_TOKENS
    applicability_call = call_cost(settings.APPLICABILITY_LLM, applicability_input, APPLICABILITY_OUTPUT_TOKENS)
    judge_input = TRANSCRIPT_TOKENS + JUDGE_BODY_TOKENS

    for eval_definition in evals:
        judged_pairs = float(conversations)
        if eval_definition.applicability_body.strip():
            estimate.has_applicability = True
            judged_pairs = conversations * APPLICABLE_RATE
            if applicability_call is None:
                estimate.note_unpriced(settings.APPLICABILITY_LLM)
            else:
                estimate.applicability_usd += conversations * applicability_call * applicability_factor

        for slot in eval_judge_slots(eval_definition, judge_source, panel):
            model = slot["model_identifier"]
            if slot.get("effort", "none") != "none":
                estimate.has_thinking_judges = True
            judge_call = call_cost(model, judge_input, JUDGE_OUTPUT_TOKENS)
            if judge_call is None:
                estimate.note_unpriced(model)
                continue
            estimate.judges_usd += judged_pairs * judge_call * factor(slot.get("provider", ""))
    return estimate


def estimate_persona(conversations: int, persona_model: str) -> float | None:
    """The learner side of generating ``conversations``; None when the model has no price on file."""
    per_conversation = call_cost(
        persona_model, PERSONA_INPUT_TOKENS_PER_CONVERSATION, PERSONA_OUTPUT_TOKENS_PER_CONVERSATION
    )
    if per_conversation is None:
        return None
    return conversations * per_conversation


def format_usd(amount: float) -> str:
    """Cents below $10 ("$0.06"), whole dollars above ("$2,576")."""
    if 0 < amount < 0.01:
        return "under $0.01"
    if amount < 10:
        return f"${amount:.2f}"
    return f"${amount:,.0f}"


def judging_amount_text(estimate: EvalRunEstimate) -> str:
    """"$2,473 ($1,192 for applicability checks, $1,281 for judging)", or just the total when nothing is checked."""
    total = format_usd(estimate.total_usd)
    if estimate.applicability_usd == 0:
        return total
    applicability = format_usd(estimate.applicability_usd)
    judges = format_usd(estimate.judges_usd)
    return f"{total} ({applicability} for applicability checks, {judges} for judging)"


def unpriced_text(model_identifiers: list[str]) -> str:
    """"claude-x has no price on file" or "a, b have no price on file"."""
    names = ", ".join(model_identifiers)
    if len(model_identifiers) == 1:
        return f"{names} has no price on file"
    return f"{names} have no price on file"


def judging_caveats(estimate: EvalRunEstimate) -> list[str]:
    caveats = []
    if estimate.has_applicability:
        caveats.append(f"It assumes criteria with an applicability check apply to {APPLICABLE_RATE:.0%} of conversations.")
    if estimate.batch:
        caveats.append("It includes the batch discount on the calls that go through a Batch API.")
    if estimate.has_thinking_judges:
        caveats.append("Judges that use thinking will cost more.")
    if estimate.unpriced_models:
        caveats.append(f"{unpriced_text(estimate.unpriced_models)}, so those calls aren't counted.")
    return caveats


def eval_run_estimate_text(estimate: EvalRunEstimate) -> str:
    if not estimate.is_priced:
        return f"Can't estimate: {unpriced_text(estimate.unpriced_models)}."
    sentences = [
        f"About {judging_amount_text(estimate)}.",
        "This is a rough estimate based on typical conversation and prompt lengths.",
    ]
    sentences.extend(judging_caveats(estimate))
    return " ".join(sentences)
