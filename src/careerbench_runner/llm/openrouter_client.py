"""OpenRouter client for persona LLM completions (OpenAI-compatible chat completions)."""
from __future__ import annotations

from typing import Any

import httpx
from django.conf import settings

from careerbench_runner.llm.anthropic_client import THINKING_MAX_TOKENS, content_blocks
from careerbench_runner.llm.config import effort_from_settings
from careerbench_runner.llm.openai_client import OpenAIClient
from careerbench_runner.llm.ratelimit import RateLimitGuard


def fetch_model_list() -> list[dict[str, Any]]:
    """OpenRouter's public model catalogue (no key needed). Raises ``httpx.HTTPError``, or
    ``ValueError`` when the body isn't JSON."""
    resp = httpx.get(f"{settings.OPENROUTER_BASE_URL.rstrip('/')}/models", timeout=10.0)
    resp.raise_for_status()
    return resp.json().get("data", [])


def check_model_exists(model: str) -> None:
    """Reject a model id OpenRouter does not serve, so a typo fails here and not in every transcript."""
    try:
        catalogue = fetch_model_list()
    except (httpx.HTTPError, ValueError) as exc:
        raise ValueError(f"Could not check the model against OpenRouter's model list: {exc}") from exc
    known = {m.get("id") for m in catalogue}
    if model not in known:
        raise ValueError(f"OpenRouter does not serve a model called {model!r} (GET /models)")


class OpenRouterClient(OpenAIClient):
    """Persona completions through OpenRouter.

    ``reasoning_effort`` (``low``, ``medium``, ``high``, or ``none`` for no
    reasoning) is the job's persona effort; when omitted it comes from the
    Anthropic thinking settings, so a Claude persona served through OpenRouter
    thinks the way it does on the Anthropic API, under the same token ceiling.
    """

    provider = "openrouter"

    def __init__(
        self,
        reasoning_effort: str | None = None,
        timeout: float = 120.0,
        max_retries: int | None = None,
        rate_limits: RateLimitGuard | None = None,
    ) -> None:
        if not settings.OPENROUTER_API_KEY:
            raise ValueError("OPENROUTER_API_KEY is required")
        super().__init__(
            api_key=settings.OPENROUTER_API_KEY,
            base_url=settings.OPENROUTER_BASE_URL,
            timeout=timeout,
            max_retries=max_retries,
            rate_limits=rate_limits,
        )
        effort = reasoning_effort or effort_from_settings()
        self.reasoning_effort = None if effort == "none" else effort

    def _completion_kwargs(self, temperature: float, max_tokens: int) -> dict[str, Any]:
        """With reasoning on, the ceiling covers reasoning and reply together, as on Anthropic."""
        if not self.reasoning_effort:
            return super()._completion_kwargs(temperature, max_tokens)
        return {
            "temperature": temperature,
            "max_tokens": THINKING_MAX_TOKENS,
            "extra_body": {"reasoning": {"effort": self.reasoning_effort}},
        }

    def _structured_kwargs(self, temperature: float, max_tokens: int) -> dict[str, Any]:
        return {"temperature": temperature, "max_tokens": max_tokens}

    def _cache_kwargs(self, prompt: str, cacheable_prefix_chars: int) -> dict[str, str]:
        """None: ``prompt_cache_key`` and ``prompt_cache_retention`` are OpenAI-only parameters."""
        return {}

    def completion_messages(
        self,
        prompt: str,
        model: str,
        cache_block_ends: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        """Claude through OpenRouter gets Anthropic-style content parts; other models do not."""
        if not model.startswith("anthropic/"):
            return super().completion_messages(prompt, model, cache_block_ends)
        content = content_blocks(prompt, cache_block_ends)
        return [{"role": "user", "content": content}]
