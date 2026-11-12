"""Applicability + judge execution for eval pairs."""
from __future__ import annotations

import logging

from django.conf import settings

from careerbench_runner.evals.schemas import ApplicabilityVerdict, JudgeVerdict
from careerbench_runner.evals.transcript import inject_transcript
from careerbench_runner.llm import create_llm_client

logger = logging.getLogger(__name__)


async def run_applicability(
    applicability_body: str,
    transcript: str,
    provider: str,
    model: str,
) -> ApplicabilityVerdict:
    """Score applicability once for a chat×eval pair."""
    if not applicability_body.strip():
        return ApplicabilityVerdict(
            applicable=True, reasoning="No applicability gate; always applies."
        )
    client = create_llm_client(provider)
    prompt = inject_transcript(applicability_body, transcript)
    try:
        return await client.generate_structured(
            prompt, model, ApplicabilityVerdict, temperature=0.0, max_tokens=1000
        )
    finally:
        await client.aclose()


async def run_judge(
    judge_body: str,
    transcript: str,
    provider: str,
    model: str,
    effort: str | None = None,
) -> JudgeVerdict:
    """Score one judge provider against a transcript."""
    client = create_llm_client(provider, thinking_effort=effort)
    prompt = inject_transcript(judge_body, transcript)
    try:
        return await client.generate_structured(
            prompt, model, JudgeVerdict, temperature=0.1, max_tokens=2000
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
