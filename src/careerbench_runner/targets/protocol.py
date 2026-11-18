"""The contract a target interface implements.

A *target* is the advisor a synthetic persona talks to. A *target interface* is a
Django app (see ``targets/interfaces/``) that registers a
:class:`~targets.registry.TargetInterface` and implements two things from this module:

* a :class:`TargetSession`: one conversation with the advisor, driven turn by turn
  by :class:`conversation.runner.ConversationRunner`;
* the hooks on :class:`~targets.registry.TargetInterface` it wants to override
  (how a target is created and described, what a job may pass as options...).

Everything here is framework-free on purpose so a third-party interface can be
tested without the database.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from careerbench_runner.jobs.models import Transcript
    from careerbench_runner.targets.models import Target

# ── Turn types ───────────────────────────────────────────────────────────────


@dataclass
class AdvisorEvent:
    """Something the advisor did during its turn besides answering (tool call, thinking...)."""

    kind: str  # tool_use | tool_result | thinking | system
    name: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    is_error: bool = False


@dataclass
class AdvisorTurn:
    """What the advisor produced in reply to one learner message.

    ``advisor_text`` is the reply. ``usage_data`` carries token
    counts (``prompt_tokens``, ``completion_tokens`` or ``response_tokens``,
    ``cached_tokens``), ``latency_data`` timing (``ttft_ms``, ``total_duration_ms``,
    ``token_stats``). ``events`` are tool calls and similar, persisted as
    ``TranscriptEvent`` rows; ``cost_usd`` is what the reply cost in USD, when the
    session knows it. A conversation where no turn reports one records the AI coach's
    cost as unknown (shown as "unknown"), never $0. Identifiers a session wants kept (its
    user, chat or agent session) go on ``Transcript.session_ref``, written by the
    session itself.
    """

    advisor_text: str = ""
    learner_message_uuid: str | None = None
    advisor_message_uuid: str | None = None
    usage_data: dict[str, Any] = field(default_factory=dict)
    latency_data: dict[str, Any] = field(default_factory=dict)
    events: list[AdvisorEvent] = field(default_factory=list)
    cost_usd: float | None = None


# ── Errors ───────────────────────────────────────────────────────────────────


class AdvisorError(Exception):
    """The advisor failed in a way that ends the conversation.

    ``reason`` becomes the transcript's ``completion_reason``.
    """

    def __init__(self, message: str, *, reason: str = "api_error") -> None:
        self.reason = reason
        super().__init__(message)


class SessionConnectError(AdvisorError):
    """The session could not be opened (server unreachable, skill missing...)."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message, reason=reason)


class AdvisorSoftError(AdvisorError):
    """The advisor answered with an error turn that is worth storing and re-sending.

    The runner persists ``turn`` as an error message, then re-sends the same
    persona message up to ``max_attempts`` times, sleeping ``backoff(attempt)``
    seconds between attempts. Raised, for example, when the advisor streams an apology.
    """

    def __init__(
        self,
        message: str,
        *,
        turn: AdvisorTurn,
        max_attempts: int = 1,
        backoff: Callable[[int], float] | None = None,
    ) -> None:
        self.turn = turn
        self.max_attempts = max(1, max_attempts)
        self._backoff = backoff
        super().__init__(message, reason="api_error")

    def backoff(self, attempt: int) -> float:
        return float(self._backoff(attempt)) if self._backoff else 0.0


# ── Session ──────────────────────────────────────────────────────────────────


class TargetSession(ABC):
    """The advisor's side of one conversation.

    Constructed once per transcript by the target interface (``create_session``),
    then driven by the runner: ``open`` → ``send_learner_message`` per learner turn
    → ``close``. The runner plays the learner; the session delivers each learner
    message to the advisor it wraps and returns the advisor's turn.
    Implementations persist their own identifiers on the transcript when they
    have some (an advisor-side user and chat, an agent session id) and raise
    :class:`AdvisorError` subclasses for failures the runner should record.
    """

    def __init__(self, transcript: Transcript, **kwargs: Any) -> None:
        self.transcript = transcript

    @abstractmethod
    async def open(self) -> None:
        """Create whatever session the advisor needs (user, chat, SDK client)."""

    @abstractmethod
    async def send_learner_message(self, learner_message: str) -> AdvisorTurn:
        """Deliver one learner message to the advisor and return the advisor's turn."""

    @abstractmethod
    async def close(self) -> None:
        """Release the session. Called from ``finally``; must tolerate a half-open session."""
