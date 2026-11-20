"""Factory for the decision-model clients behind an eval's decision steps."""
from __future__ import annotations

from django.conf import settings

from careerbench_runner.llm.decision_base import BaseDecisionClient


def decision_model(step_model: str | None) -> tuple[str, str]:
    """``(provider, model)`` a decision step runs on.

    A model the step names is ``vendor/model``, and its vendor is the provider; a step that
    names none runs on ``DECISION_MODEL`` at ``DAG_DECISION_PROVIDER``. The model id goes to
    the provider whole.

    Raises:
        ValueError: If the step's model has no vendor.
    """
    if step_model:
        vendor, _, name = step_model.partition("/")
        if not vendor or not name:
            raise ValueError(f"model {step_model!r} must be vendor/model")
        return vendor, step_model
    return settings.DAG_DECISION_PROVIDER, settings.DECISION_MODEL


def decision_client_class(provider: str | None = None) -> type[BaseDecisionClient]:
    """The client class of a decision provider; ``None`` uses ``DAG_DECISION_PROVIDER``.

    Raises:
        ValueError: If the provider is unknown.
    """
    resolved = provider or settings.DAG_DECISION_PROVIDER

    if resolved == "fastino":
        from careerbench_runner.llm.fastino_client import FastinoClient
        return FastinoClient

    raise ValueError(f"Unknown decision provider: {resolved!r}. Supported: 'fastino'.")


def create_decision_client(provider: str | None = None) -> BaseDecisionClient:
    """Instantiate a decision client; ``None`` uses ``DAG_DECISION_PROVIDER``.

    Raises:
        ValueError: If the provider is unknown.
        DecisionModelError: If the provider isn't configured (no API key).
    """
    return decision_client_class(provider)()
