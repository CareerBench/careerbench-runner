"""Applicability + judge execution for eval pairs."""
from __future__ import annotations

import asyncio
import logging

from django.conf import settings

from careerbench_runner.evals.schemas import ApplicabilityVerdict, JudgeVerdict
from careerbench_runner.evals.token_updates import cost_for_usage
from careerbench_runner.evals.transcript import cache_prefix_chars, split_transcript_prompt
from careerbench_runner.llm import create_llm_client
from careerbench_runner.llm.usage import LLMUsage

logger = logging.getLogger(__name__)


async def run_applicability(
    applicability_body: str,
    transcript: str,
    provider: str,
    model: str,
    effort: str | None = None,
) -> tuple[ApplicabilityVerdict, LLMUsage]:
    """Score applicability once for a chat×eval pair."""
    if not applicability_body.strip():
        return (
            ApplicabilityVerdict(applicable=True, reasoning="No applicability gate; always applies."),
            LLMUsage(),
        )
    client = create_llm_client(provider, thinking_effort=effort)
    prefix, suffix = split_transcript_prompt(applicability_body, transcript)
    try:
        return await client.generate_structured(
            prefix + suffix,
            model,
            ApplicabilityVerdict,
            temperature=0.0,
            max_tokens=1000,
            cacheable_prefix_chars=cache_prefix_chars(prefix),
        )
    finally:
        await client.aclose()


async def run_gate(
    applicability_body: str, transcript: str, slots: list[dict]
) -> tuple[ApplicabilityVerdict, LLMUsage, float]:
    """The gate's verdict for a chat×eval pair: one call per slot (``evals.judges`` gate slots), by majority.

    Returns the verdict, the summed token usage, and the USD of every call priced on its own model.
    """
    if len(slots) == 1 or not applicability_body.strip():
        slot = slots[0]
        verdict, usage = await run_applicability(
            applicability_body, transcript, slot["provider"], slot["model_identifier"], slot.get("effort")
        )
        return verdict, usage, cost_for_usage(usage, slot["model_identifier"])
    outcomes = await asyncio.gather(
        *(
            run_applicability(applicability_body, transcript, s["provider"], s["model_identifier"], s.get("effort"))
            for s in slots
        ),
        return_exceptions=True,
    )
    return decide_gate(slots, outcomes)


def decide_gate(
    slots: list[dict],
    outcomes: list[tuple[ApplicabilityVerdict, LLMUsage] | BaseException],
) -> tuple[ApplicabilityVerdict, LLMUsage, float]:
    """A majority of the votes decides; a failed vote counts only when the others can't reach one.

    Token usage and USD are the sums over successful votes (failed votes contribute nothing).
    """
    needed = len(slots) // 2 + 1
    repeated = len({s["model_identifier"] for s in slots}) < len(slots)
    applies = 0
    declines = 0
    lines = []
    usage = LLMUsage()
    cost = 0.0
    for slot, outcome in zip(slots, outcomes, strict=True):
        name = slot["model_identifier"] + (f" (vote {slot.get('vote_index', 0) + 1})" if repeated else "")
        if isinstance(outcome, BaseException):
            lines.append(f"{name}: failed: {outcome}")
            continue
        verdict, call_usage = outcome
        usage = usage + call_usage
        cost += cost_for_usage(call_usage, slot["model_identifier"])
        if verdict.applicable:
            applies += 1
            lines.append(f"{name}: applies. {verdict.reasoning.strip()}")
        else:
            declines += 1
            lines.append(f"{name}: does not apply. {verdict.reasoning.strip()}")
    if applies < needed and declines < needed:
        raise ValueError(
            f"{applies} applies, {declines} does not, of {len(slots)} votes: no majority. " + " | ".join(lines)
        )
    return (
        ApplicabilityVerdict(
            applicable=applies >= needed,
            reasoning=f"{applies} of {len(slots)} judges say it applies.\n" + "\n".join(lines),
        ),
        usage,
        cost,
    )


async def run_judge(
    judge_body: str,
    transcript: str,
    provider: str,
    model: str,
    effort: str | None = None,
) -> tuple[JudgeVerdict, LLMUsage]:
    """Score one judge provider against a transcript."""
    client = create_llm_client(provider, thinking_effort=effort)
    prefix, suffix = split_transcript_prompt(judge_body, transcript)
    try:
        return await client.generate_structured(
            prefix + suffix,
            model,
            JudgeVerdict,
            temperature=0.1,
            max_tokens=2000,
            cacheable_prefix_chars=cache_prefix_chars(prefix),
        )
    finally:
        await client.aclose()


def judge_effort(run, provider: str) -> str | None:
    """The stored thinking effort for this provider on the run, if any."""
    wanted = (provider or "").strip().lower()
    for item in run.judges or []:
        if str(item.get("provider") or "").strip().lower() == wanted:
            effort = item.get("effort")
            return str(effort) if effort else None
    return None


def row_effort(row) -> str | None:
    """The effort stored on a judge row; rows written before rows carried it fall back to the run's panel."""
    if row.effort:
        return row.effort
    return judge_effort(row.eval_run, row.judge_provider)


def default_applicability_provider() -> str:
    return getattr(settings, "APPLICABILITY_LLM_PROVIDER", "anthropic")


def default_applicability_model() -> str:
    return settings.APPLICABILITY_LLM
