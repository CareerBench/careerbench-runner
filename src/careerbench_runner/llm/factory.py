"""Factory for creating configured LLM clients."""
from __future__ import annotations

from django.conf import settings

from careerbench_runner.llm.base import BaseLLMClient


def create_llm_client(
    provider: str | None = None,
    *,
    thinking_effort: str | None = None,
) -> BaseLLMClient:
    """
    Instantiate an LLM client.

    Args:
        provider: ``openai`` | ``anthropic`` | ``openrouter`` | ``vertexai``. When ``None``, uses
            ``PERSONA_LLM_PROVIDER`` (persona default).
        thinking_effort: Thinking effort (``low``, ``medium``, ``high``), or
            ``none`` to turn thinking off. When set, the Anthropic client uses
            adaptive thinking at that effort and the OpenRouter client asks for
            reasoning at it, instead of the ``ANTHROPIC_THINKING_*`` settings;
            the OpenAI client sends it as ``reasoning_effort``; the Vertex AI client
            does not send it (Gemini thinks at its default).

    Returns:
        Configured LLM client instance.

    Raises:
        ValueError: If the provider is unknown.
    """
    resolved = provider or settings.PERSONA_LLM_PROVIDER

    if resolved == "openai":
        from careerbench_runner.llm.openai_client import OpenAIClient
        return OpenAIClient(reasoning_effort=thinking_effort)

    if resolved == "anthropic":
        from careerbench_runner.llm.anthropic_client import AnthropicClient
        if thinking_effort == "none":
            return AnthropicClient(thinking_type="disabled")
        if thinking_effort:
            return AnthropicClient(thinking_type="adaptive", thinking_effort=thinking_effort)
        return AnthropicClient()

    if resolved == "openrouter":
        from careerbench_runner.llm.openrouter_client import OpenRouterClient
        return OpenRouterClient(reasoning_effort=thinking_effort)

    if resolved == "vertexai":
        if not settings.VERTEXAI_JUDGES_ENABLED:
            raise ValueError("vertexai judges are disabled (VERTEXAI_JUDGES_ENABLED)")
        from careerbench_runner.llm.vertexai_client import VertexAIClient
        return VertexAIClient()

    raise ValueError(
        f"Unknown LLM provider: {resolved!r}. "
        f"Supported: 'openai', 'anthropic', 'openrouter', 'vertexai'."
    )
