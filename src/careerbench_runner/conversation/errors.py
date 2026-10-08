"""Conversation-level errors."""
from __future__ import annotations

from careerbench_runner.core.errors import CareerBenchError


class OrchestrationError(CareerBenchError):
    """A conversation could not be completed; the transcript is marked failed."""
