"""Persona / judge LLM provider errors."""
from __future__ import annotations

from careerbench_runner.core.errors import CareerBenchError


class OpenAIError(CareerBenchError):
    """OpenAI API interaction failed."""


class AnthropicError(CareerBenchError):
    """Anthropic API interaction failed."""


class VertexAIError(CareerBenchError):
    """Vertex AI (Gemini) API interaction failed."""
