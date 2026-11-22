"""Back-of-envelope dollar estimates for the cost reviews.

Rubric sizes are measured from each eval's text. Transcript sizes are measured from a
dataset's stored messages when it already exists; before a dataset is generated they are
guessed from its message cap (``SyntheticJob.max_messages``), as are the learner's tokens.
Characters become tokens at ``CHARACTERS_PER_TOKEN``, so even measured sizes are
approximate. Prices come from ``llm.pricing.MODEL_PRICING``; a model missing from it
can't be estimated. Every prompt is priced at the full input rate as if nothing were read
from the prompt cache, which overstates the input side when ``JUDGE_PROMPT_CACHE``
or ``GENERATION_PROMPT_CACHE`` is on.
``JUDGE_OUTPUT_TOKENS`` includes typical thinking, but some conversations or judges
trigger more.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from django.conf import settings
from django.db.models import Count, Q, Sum
from django.db.models.functions import Length

from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.evals.executor import default_applicability_model, default_applicability_provider
from careerbench_runner.evals.judges import eval_gate_slots, eval_judge_slots, gate_slot
from careerbench_runner.evals.transcript import (
    ADVISOR_LABEL,
    LEARNER_LABEL,
    MESSAGE_SEPARATOR,
    TRANSCRIPT_HEADER,
    TRANSCRIPT_PLACEHOLDER,
)
from careerbench_runner.jobs.enums import MessageRole, TranscriptStatus
from careerbench_runner.jobs.models import Message, SyntheticJob
from careerbench_runner.llm.batch import BATCH_PRICE_FACTOR
from careerbench_runner.llm.cost import pricing_for

# Claude's tokenizers average roughly this on English prose; other providers and newer
# Claude models split text somewhat differently.
CHARACTERS_PER_TOKEN = 4
# The per-message and per-turn sizes below were fitted on one Sonnet 4.6 learner job capped at
# 40 messages (20 learner turns). Conversations averaged about 80% of the cap, because the
# persona often ends the chat once it is satisfied.
TYPICAL_SHARE_OF_MAX_MESSAGES = 0.8
# Both sides averaged; only used before a dataset exists, since afterwards it's measured.
TRANSCRIPT_TOKENS_PER_MESSAGE = 120
APPLICABILITY_OUTPUT_TOKENS = 300
# Includes typical thinking; some conversations or judges trigger much more.
JUDGE_OUTPUT_TOKENS = 750
# Each learner turn resends the persona prompt and the whole history, so input really grows faster
# than linearly with the cap. Well above 20 learner turns, these figures run low.
PERSONA_INPUT_TOKENS_PER_TURN = 3200
PERSONA_OUTPUT_TOKENS_PER_TURN = 90
# Share of gated pairs whose applicability check says the eval applies; the rest are never judged.
APPLICABLE_RATE = 0.55


def expected_messages(max_messages: int) -> float:
    """Messages (both sides) a conversation typically reaches before it ends or hits the cap."""
    return max_messages * TYPICAL_SHARE_OF_MAX_MESSAGES


def guess_transcript_tokens(max_messages: int) -> int:
    """A guess at one transcript's size, for a dataset that hasn't been generated yet."""
    messages = expected_messages(max_messages)
    return round(messages * TRANSCRIPT_TOKENS_PER_MESSAGE)


def measure_transcript_tokens(job: SyntheticJob) -> int:
    """Average tokens of one judged transcript (as ``format_transcript`` renders it) over the job's completed conversations.

    Sums message lengths in SQL instead of rendering every transcript, so large datasets stay cheap.
    0 when no conversation has completed.
    """
    conversations = job.transcripts.filter(status=TranscriptStatus.COMPLETED).count()
    if conversations == 0:
        return 0
    judged_messages = Message.objects.filter(
        transcript__parent_job=job,
        transcript__status=TranscriptStatus.COMPLETED,
        is_error=False,
    ).exclude(text_content="")
    totals = judged_messages.aggregate(
        characters=Sum(Length("text_content")),
        learner_messages=Count("id", filter=Q(type=MessageRole.LEARNER)),
        advisor_messages=Count("id", filter=Q(type=MessageRole.ADVISOR)),
    )
    learner_label_characters = totals["learner_messages"] * (len(LEARNER_LABEL) + len(MESSAGE_SEPARATOR))
    advisor_label_characters = totals["advisor_messages"] * (len(ADVISOR_LABEL) + len(MESSAGE_SEPARATOR))
    header_characters = conversations * len(TRANSCRIPT_HEADER)
    total_characters = (
        (totals["characters"] or 0) + learner_label_characters + advisor_label_characters + header_characters
    )
    characters_per_conversation = total_characters / conversations
    return round(characters_per_conversation / CHARACTERS_PER_TOKEN)


def rubric_tokens(body: str) -> int:
    """Tokens of an applicability or judge body, not counting the transcript it wraps."""
    rubric = body.replace(TRANSCRIPT_PLACEHOLDER, "")
    return round(len(rubric) / CHARACTERS_PER_TOKEN)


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
    # An llm step that calls tools makes several calls, so its estimate is a floor.
    has_tool_steps: bool = False
    has_dag_evals: bool = False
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
    transcript_tokens: int,
) -> EvalRunEstimate:
    """Applicability and judge spend for scoring ``conversations`` against ``evals``.

    Only evals with an applicability body are gated; the others judge every pair.
    ``transcript_tokens`` is one transcript's size, measured or guessed by the caller;
    each eval's rubrics are measured here. An eval declared as steps is priced per llm step
    (``estimate_dag_eval``); its pairs run sync even in a batch run, so they get no discount.
    """
    estimate = EvalRunEstimate(batch=batch)
    default_gate = gate_slot(default_applicability_provider(), default_applicability_model())
    dag_usd = 0.0

    for eval_definition in evals:
        if eval_definition.dag:
            estimate.has_dag_evals = True
            slots = eval_judge_slots(eval_definition, judge_source, panel)
            per_conversation = estimate_dag_eval(eval_definition.dag, slots, transcript_tokens, estimate)
            dag_usd += conversations * per_conversation
            continue
        judged_pairs = float(conversations)
        judge_input = transcript_tokens + rubric_tokens(eval_definition.judge_body)
        if eval_definition.applicability_body.strip():
            estimate.has_applicability = True
            judged_pairs = conversations * APPLICABLE_RATE
            applicability_input = transcript_tokens + rubric_tokens(eval_definition.applicability_body)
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
    estimate.judges_usd += dag_usd
    return estimate


def estimate_dag_eval(
    dag: dict[str, Any],
    slots: list[dict[str, Any]],
    transcript_tokens: int,
    estimate: EvalRunEstimate,
) -> float:
    """USD for one conversation through an eval declared as steps, at the standard rate.

    Only llm steps are priced, one call each, with the transcript plus the step's prompt as
    input (a step that only reads earlier steps' output costs less). A step that depends on
    the judge slot runs once per slot, on its pinned model or else the slot's; any other step
    runs once. Decision, python and tool steps aren't priced. Records thinking, tool use and
    unpriced models on ``estimate``.
    """
    from careerbench_runner.evals.dag.spec import parse_spec

    spec = parse_spec(dag)
    total = 0.0
    for step in spec.steps.values():
        if step.type != "llm":
            continue
        if step.tools:
            estimate.has_tool_steps = True
        calls = []
        if step.id not in spec.per_slot:
            calls.append((step.model, step.effort))
        else:
            for slot in slots:
                if step.pinned:
                    calls.append((step.model, step.effort))
                else:
                    calls.append((slot["model_identifier"], step.effort or slot.get("effort")))
        call_input = transcript_tokens + rubric_tokens(step.prompt or "")
        for model, effort in calls:
            if effort and effort != "none":
                estimate.has_thinking_judges = True
            _vendor, _slash, bare_model = model.rpartition("/")
            step_call = call_cost(bare_model, call_input, JUDGE_OUTPUT_TOKENS)
            if step_call is None:
                estimate.note_unpriced(bare_model)
                continue
            total += step_call
    return total


def estimate_persona(conversations: int, persona_model: str, max_messages: int) -> float | None:
    """The learner side of generating ``conversations``; None when the model has no price on file."""
    learner_turns = expected_messages(max_messages) / 2
    input_tokens = round(learner_turns * PERSONA_INPUT_TOKENS_PER_TURN)
    output_tokens = round(learner_turns * PERSONA_OUTPUT_TOKENS_PER_TURN)
    per_conversation = call_cost(persona_model, input_tokens, output_tokens)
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


def persona_caching_caveat() -> str | None:
    """Note that the learner estimate prices every input token at the full rate when caching is on."""
    if not settings.GENERATION_PROMPT_CACHE:
        return None
    return (
        "Prompt caching can lower the learner (persona) estimate: "
        f"it assumes about {PERSONA_INPUT_TOKENS_PER_TURN:,} full-price input tokens per learner turn."
    )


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
    if estimate.has_tool_steps:
        caveats.append(
            "Counts each step that calls tools as one call, but a tool loop makes several, so treat this as a lower bound."
        )
    if estimate.batch and estimate.has_dag_evals:
        caveats.append("Criteria declared as steps always run sync, so they get no batch discount.")
    if estimate.unpriced_models:
        caveats.append(f"{unpriced_text(estimate.unpriced_models)}, so those calls aren't counted.")
    return caveats


def eval_run_estimate_text(estimate: EvalRunEstimate) -> str:
    """The headline amount; ``judging_caveats`` lists what it assumes."""
    if not estimate.is_priced:
        return f"Can't estimate: {unpriced_text(estimate.unpriced_models)}."
    return (
        f"About {judging_amount_text(estimate)}. "
        "This is a rough estimate based on this dataset's conversation lengths and each criterion's rubric."
    )
