"""Back-of-envelope dollar estimates for the cost reviews.

The token counts below are rough averages, not measurements of the dataset at hand, so
the estimates only say what order of magnitude to expect. Prices come from
``llm.pricing.MODEL_PRICING``; a model missing from it can't be estimated. Every prompt
is priced at the full input rate as if nothing were read from the prompt cache, which
overstates the input side when ``JUDGE_PROMPT_CACHE`` is on. ``JUDGE_OUTPUT_TOKENS``
includes typical thinking, but some conversations or judges trigger more.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from django.conf import settings

from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.evals.executor import default_applicability_model, default_applicability_provider
from careerbench_runner.evals.judges import eval_gate_slots, eval_judge_slots, gate_slot
from careerbench_runner.llm.batch import BATCH_PRICE_FACTOR
from careerbench_runner.llm.cost import pricing_for

# A finished conversation, both sides; it is injected into every applicability and judge prompt.
# Grows with how verbose the advisor and persona are and with the max message turns.
TRANSCRIPT_TOKENS = 3000
APPLICABILITY_BODY_TOKENS = 3200
APPLICABILITY_OUTPUT_TOKENS = 300
JUDGE_BODY_TOKENS = 5000
# Includes typical thinking; some conversations or judges trigger much more.
JUDGE_OUTPUT_TOKENS = 750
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
    batch: bool,
) -> EvalRunEstimate:
    """Applicability and judge spend for scoring ``conversations`` against ``evals``.

    Only evals with an applicability body are gated; the others judge every pair.
    """
    estimate = EvalRunEstimate(batch=batch)
    applicability_input = TRANSCRIPT_TOKENS + APPLICABILITY_BODY_TOKENS
    default_gate = gate_slot(default_applicability_provider(), default_applicability_model())
    judge_input = TRANSCRIPT_TOKENS + JUDGE_BODY_TOKENS

    for eval_definition in evals:
        judged_pairs = float(conversations)
        if eval_definition.applicability_body.strip():
            estimate.has_applicability = True
            judged_pairs = conversations * APPLICABLE_RATE
            for gate in eval_gate_slots(eval_definition, judge_source, default_gate):
                model = gate["model_identifier"]
                if gate.get("effort", "none") != "none":
                    estimate.has_thinking_judges = True
                applicability_call = call_cost(model, applicability_input, APPLICABILITY_OUTPUT_TOKENS)
                if applicability_call is None:
                    estimate.note_unpriced(model)
                else:
                    estimate.applicability_usd += conversations * applicability_call

        for slot in eval_judge_slots(eval_definition, judge_source, panel):
            model = slot["model_identifier"]
            if slot.get("effort", "none") != "none":
                estimate.has_thinking_judges = True
            judge_call = call_cost(model, judge_input, JUDGE_OUTPUT_TOKENS)
            if judge_call is None:
                estimate.note_unpriced(model)
                continue
            estimate.judges_usd += judged_pairs * judge_call

    if batch:
        estimate.applicability_usd *= BATCH_PRICE_FACTOR
        estimate.judges_usd *= BATCH_PRICE_FACTOR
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


def format_reported_usd(reported_usd: float, unknown_count: int) -> str:
    """A cost some conversations may not have reported: "unknown" when none did, "$1.20 + unknown" when only some did."""
    if not unknown_count:
        return format_usd(reported_usd)
    if reported_usd <= 0:
        return "unknown"
    return f"{format_usd(reported_usd)} + unknown"


def judging_amount_text(estimate: EvalRunEstimate) -> str:
    """"$6,293 ($2,623 for applicability checks, $3,670 for judging)", or just the total when nothing is checked."""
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
    """One sentence per assumption behind the judging estimate, shown as a bulleted list."""
    caveats = []
    if estimate.has_applicability:
        caveats.append(f"Assumes criteria with an applicability check apply to {APPLICABLE_RATE:.0%} of conversations.")
    if estimate.batch:
        caveats.append("Includes the batch discount.")
    if estimate.has_thinking_judges:
        caveats.append(
            "Includes typical thinking, but some conversations or judges trigger more thinking than others."
        )
    caching_applies = settings.JUDGE_PROMPT_CACHE and estimate.total_usd > 0
    if caching_applies and estimate.batch:
        # Batch cache hits are best-effort, and a miss usually pays the 2x one-hour cache write.
        caveats.append(
            "Prompt caching can lower this by up to about 40%. "
            "In some cases when the cache hit rate is low, a batch run can cost more than this estimate."
        )
    elif caching_applies:
        caveats.append("Prompt caching can lower this by up to about 40%.")
    if estimate.unpriced_models:
        caveats.append(f"{unpriced_text(estimate.unpriced_models)}, so those calls aren't counted.")
    return caveats


def eval_run_estimate_text(estimate: EvalRunEstimate) -> str:
    """The headline amount; ``judging_caveats`` lists what it assumes."""
    if not estimate.is_priced:
        return f"Can't estimate: {unpriced_text(estimate.unpriced_models)}."
    return (
        f"About {judging_amount_text(estimate)}. "
        "This is a rough estimate based on typical conversation and prompt lengths."
    )
