"""Applicability + judge execution for eval pairs."""
from __future__ import annotations

import logging

from asgiref.sync import sync_to_async
from django.conf import settings

from careerbench_runner.evals import tool_servers
from careerbench_runner.evals.output_schema import StructuredVerdict, read_output
from careerbench_runner.evals.schemas import ApplicabilityVerdict, JudgeVerdict, ToolCallsMixin
from careerbench_runner.evals.transcript import inject_transcript
from careerbench_runner.llm import create_llm_client

logger = logging.getLogger(__name__)


async def run_applicability(
    applicability_body: str,
    transcript: str,
    provider: str,
    model: str,
    tools: list[dict] | None = None,
) -> ApplicabilityVerdict:
    """Score applicability once for a chat×eval pair; ``tools`` is the gate's ``tools`` frontmatter."""
    if not applicability_body.strip():
        return ApplicabilityVerdict(
            applicable=True, reasoning="No applicability gate; always applies."
        )
    prompt = inject_transcript(applicability_body, transcript)
    if tools:
        return await run_with_tools(prompt, provider, model, None, ApplicabilityVerdict, tools, max_tokens=1000)
    client = create_llm_client(provider)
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
    tools: list[dict] | None = None,
    output_schema: dict | None = None,
) -> JudgeVerdict | StructuredVerdict:
    """Score one judge provider against a transcript.

    ``tools`` is the judge's ``tools`` frontmatter; ``output_schema`` the eval's output.schema.json,
    which makes the judge return JSON in that shape (a ``StructuredVerdict``) instead of a ``JudgeVerdict``.
    """
    prompt = inject_transcript(judge_body, transcript)
    if output_schema:
        return await run_structured_judge(prompt, provider, model, effort, tools, output_schema)
    if tools:
        return await run_with_tools(prompt, provider, model, effort, JudgeVerdict, tools, max_tokens=2000)
    client = create_llm_client(provider, thinking_effort=effort)
    try:
        return await client.generate_structured(
            prompt, model, JudgeVerdict, temperature=0.1, max_tokens=2000
        )
    finally:
        await client.aclose()


async def run_with_tools(
    prompt: str,
    provider: str,
    model: str,
    effort: str | None,
    response_model: type[ToolCallsMixin],
    tools: list[dict],
    max_tokens: int,
) -> ToolCallsMixin:
    """A verdict from a model that calls the prompt's MCP tools first; the calls ride on ``verdict.tool_calls``."""
    if provider != tool_servers.TOOL_PROVIDER:
        raise ValueError(f"prompts that call tools run on {tool_servers.TOOL_PROVIDER} only, not {provider}")
    client = create_llm_client(provider, thinking_effort=effort)
    try:
        verdict, calls = await client.generate_structured_with_tools(
            prompt, model, response_model, await sync_to_async(tool_servers.bind)(tools), max_tokens=max_tokens
        )
    finally:
        await client.aclose()
    verdict._tool_calls = calls
    return verdict


async def run_structured_judge(
    prompt: str,
    provider: str,
    model: str,
    effort: str | None,
    tools: list[dict] | None,
    schema: dict,
) -> StructuredVerdict:
    """A judge whose eval has an output.schema.json: it returns JSON in that shape, tools or not."""
    if provider != tool_servers.TOOL_PROVIDER:
        raise ValueError(f"judges with an output.schema.json run on {tool_servers.TOOL_PROVIDER} only, not {provider}")
    servers = await sync_to_async(tool_servers.bind)(tools) if tools else []
    client = create_llm_client(provider, thinking_effort=effort)
    try:
        output, calls = await client.generate_json_with_tools(prompt, model, schema, servers, max_tokens=4000)
    finally:
        await client.aclose()
    return read_output(output, schema, calls)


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
