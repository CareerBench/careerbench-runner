"""Abstract base class for the decision models behind an eval's decision steps."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, ClassVar


class DecisionModelError(Exception):
    """A decision-model request failed; ``status`` is the HTTP status when there was one."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class BaseDecisionClient(ABC):
    """Interface for decision-model providers: typed questions over a state, typed answers.

    Subclasses set ``provider`` (the name ``DAG_DECISION_PROVIDER`` and a step's
    ``vendor/model`` use). A question is ``{type, instructions, criteria?}``, ``type`` being
    ``noul`` (yes/no), ``choice`` (one key of ``criteria``) or ``score`` (one level of
    ``criteria``).
    """

    provider: ClassVar[str] = ""

    @classmethod
    def configuration_problem(cls) -> str | None:
        """Why this deployment can't call the provider (a missing key), or None."""
        return None

    @abstractmethod
    async def decide(self, model: str, state: Any, questions: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Answer every question about ``state`` (text or JSON).

        Returns ``{"answers": {qid: answer}, "usage": {"input_tokens": n}}``, each answer
        ``{type, value, confidence, probabilities}``: the chosen key, the level, or True/False.
        Raises ``DecisionModelError`` when the request fails.
        """

    async def aclose(self) -> None:
        """Release the provider connection pool before the event loop that owns it ends."""
