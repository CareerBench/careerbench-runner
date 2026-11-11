"""Persona / judge LLM provider errors."""
from __future__ import annotations

from careerbench_runner.core.errors import CareerBenchError


class OpenAIError(CareerBenchError):
    """OpenAI API interaction failed."""


class AnthropicError(CareerBenchError):
    """Anthropic API interaction failed."""


class ToolLoopError(AnthropicError):
    """A judge call that uses MCP tools failed; ``tool_calls`` holds the calls it made first."""

    def __init__(self, message: str, tool_calls: list[dict] | None = None) -> None:
        super().__init__(message)
        self.tool_calls = tool_calls or []
