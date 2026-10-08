"""Print the provider rate limits the configured keys are subject to.

Sends one one-token request per model CareerBench uses (persona, applicability,
judge panel, Agent SDK model when set) and prints the rate-limit headers of the
response: the organization's limit and what is left of it this minute. Costs a
fraction of a cent. Keys are never printed.
"""
from __future__ import annotations

import asyncio
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Show requests/min and tokens/min limits for every configured provider model"

    def handle(self, *args: Any, **options: Any) -> None:
        rows = asyncio.run(probe(configured_models()))
        self.stdout.write(f"{'provider':10} {'model':28} {'requests/min':>24} {'tokens/min':>28}  detail")
        for provider, model, result in rows:
            if isinstance(result, Exception):
                message = str(result).splitlines()[0][:120] if str(result) else result.__class__.__name__
                self.stdout.write(f"{provider:10} {model:28} {'error':>24}  {message}")
                continue
            self.stdout.write(
                f"{provider:10} {model:28} {result['requests']:>24} {result['tokens']:>28}  {result['detail']}"
            )
        self.stdout.write("\nlimit / remaining. Limits are per organization (workspace or project) and change with your tier.")


def configured_models() -> list[tuple[str, str]]:
    wanted = {
        (settings.PERSONA_LLM_PROVIDER, settings.PERSONA_ROLEPLAYING_LLM),
        (settings.APPLICABILITY_LLM_PROVIDER, settings.APPLICABILITY_LLM),
    }
    wanted.update((j["provider"], j["model_identifier"]) for j in settings.JUDGE_PANEL)
    return sorted(wanted)


async def probe(models: list[tuple[str, str]]) -> list[tuple[str, str, dict[str, str] | Exception]]:
    rows: list[tuple[str, str, dict[str, str] | Exception]] = []
    for provider, model in models:
        try:
            headers = await fetch_headers(provider, model)
            rows.append((provider, model, summarize(provider, headers)))
        except Exception as exc:  # report and keep going; one bad key must not hide the rest
            rows.append((provider, model, exc))
    return rows


async def fetch_headers(provider: str, model: str) -> Any:
    prompt = [{"role": "user", "content": "hi"}]
    if provider == "anthropic":
        from anthropic import AsyncAnthropic

        client = AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY, base_url=settings.ANTHROPIC_BASE_URL, max_retries=0)
        response = await client.messages.with_raw_response.create(model=model, max_tokens=1, messages=prompt)
        return response.headers
    if provider == "openai":
        from openai import AsyncOpenAI

        from careerbench_runner.llm.openai_client import _openai_sdk_base_url

        client = AsyncOpenAI(
            api_key=settings.OPENAI_API_KEY, base_url=_openai_sdk_base_url(settings.OPENAI_BASE_URL), max_retries=0
        )
        response = await client.chat.completions.with_raw_response.create(model=model, max_tokens=1, messages=prompt)
        return response.headers
    if provider == "openrouter":
        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=settings.OPENROUTER_API_KEY, base_url=settings.OPENROUTER_BASE_URL, max_retries=0)
        response = await client.chat.completions.with_raw_response.create(model=model, max_tokens=1, messages=prompt)
        return response.headers
    raise ValueError(f"unknown provider {provider!r}")


def summarize(provider: str, headers: Any) -> dict[str, str]:
    def pair(limit: str, remaining: str) -> str:
        return f"{headers.get(limit, '-')} / {headers.get(remaining, '-')}"

    if provider == "openrouter":
        # OpenRouter sends no rate-limit headers; the probe only shows the key and model answer.
        return {"requests": "-", "tokens": "-", "detail": "answered; OpenRouter publishes no per-model limits"}
    if provider == "anthropic":
        return {
            "requests": pair("anthropic-ratelimit-requests-limit", "anthropic-ratelimit-requests-remaining"),
            "tokens": pair("anthropic-ratelimit-tokens-limit", "anthropic-ratelimit-tokens-remaining"),
            "detail": "input "
            + pair("anthropic-ratelimit-input-tokens-limit", "anthropic-ratelimit-input-tokens-remaining")
            + "  output "
            + pair("anthropic-ratelimit-output-tokens-limit", "anthropic-ratelimit-output-tokens-remaining"),
        }
    return {
        "requests": pair("x-ratelimit-limit-requests", "x-ratelimit-remaining-requests"),
        "tokens": pair("x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens"),
        "detail": f"resets in {headers.get('x-ratelimit-reset-requests', '-')} / {headers.get('x-ratelimit-reset-tokens', '-')}",
    }
