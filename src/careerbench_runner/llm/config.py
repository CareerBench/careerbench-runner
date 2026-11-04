"""The persona LLM snapshot stored on every job."""
from __future__ import annotations

from typing import Any, Literal

from django.conf import settings
from pydantic import BaseModel, Field, field_validator

from careerbench_runner.conf import persona_effort, persona_provider
from careerbench_runner.core.errors import MissingProviderKey

PersonaProvider = Literal["anthropic", "openrouter"]


def effort_from_settings() -> str:
    """The persona effort the Anthropic thinking settings describe: theirs, or none when thinking is off."""
    if settings.ANTHROPIC_THINKING_TYPE in ("adaptive", "enabled"):
        return settings.ANTHROPIC_THINKING_EFFORT
    return "none"


class PersonaLLMConfig(BaseModel):
    """Persona roleplay LLM snapshot stored on a SyntheticJob.

    Uses the same ``{provider, model_identifier, temperature}`` shape as the
    eval-run ``judges`` snapshot so persona matches the rest of the model-spec
    conventions. ``effort`` is always stored resolved (an omitted one comes from
    the thinking settings at creation), so the job records how its persona ran.
    """

    provider: PersonaProvider
    model_identifier: str = Field(..., min_length=1)
    temperature: float = Field(0.7, ge=0.0, le=2.0)
    effort: str | None = Field(None, validate_default=True)

    @field_validator("provider", mode="before")
    @classmethod
    def normalize_provider(cls, value: Any) -> str:
        return persona_provider(str(value))

    @field_validator("effort", mode="before")
    @classmethod
    def resolve_effort(cls, value: Any) -> str:
        if value is None or value == "":
            return persona_effort(effort_from_settings())
        return persona_effort(str(value))

    def to_storage_payload(self) -> dict[str, Any]:
        """Serialize for SyntheticJob.persona_llm JSON storage."""
        return {
            "provider": self.provider,
            "model_identifier": self.model_identifier,
            "temperature": self.temperature,
            "effort": self.effort,
        }


def persona_snapshot_from_settings() -> dict[str, Any]:
    """Build the persona LLM snapshot from the current Django settings.

    Includes ``prompt_ruleset``, the persona prompt ruleset version in force when
    the job was created, so a realism score traces to the rules that produced it.
    """
    from careerbench_runner.conversation.prompts import PROMPT_RULESET_VERSION  # local: conversation imports llm

    config = PersonaLLMConfig(
        provider=settings.PERSONA_LLM_PROVIDER,
        model_identifier=settings.PERSONA_ROLEPLAYING_LLM,
        temperature=settings.PERSONA_TEMPERATURE,
    )
    return {**config.to_storage_payload(), "prompt_ruleset": PROMPT_RULESET_VERSION}


def persona_snapshot_from_override(override: dict[str, Any]) -> dict[str, Any]:
    """Build the persona LLM snapshot from a job submission's ``persona_llm``.

    Validated by ``PersonaLLMConfig`` and stamped with ``prompt_ruleset`` exactly
    like the settings snapshot, so realism scores stay traceable.
    """
    from careerbench_runner.conversation.prompts import PROMPT_RULESET_VERSION  # local: conversation imports llm

    config = PersonaLLMConfig.model_validate(override)
    return {**config.to_storage_payload(), "prompt_ruleset": PROMPT_RULESET_VERSION}


def check_persona_llm(persona_llm: dict[str, Any]) -> None:
    """Reject a persona that cannot run, so a job fails at submission and not in every transcript."""
    from careerbench_runner.llm.openrouter_client import check_model_exists

    if persona_llm["provider"] != "openrouter":
        return
    if not settings.OPENROUTER_API_KEY:
        raise MissingProviderKey("OPENROUTER_API_KEY")
    check_model_exists(persona_llm["model_identifier"])


def persona_llm_or_default(persona_llm: dict[str, Any] | None) -> dict[str, Any]:
    """Return the stored persona snapshot, falling back to settings.

    Pre-migration jobs have no snapshot; those fall back to the current
    settings so generation and display keep working. A snapshot stored before
    ``effort`` existed has none, and its persona follows the thinking settings
    when it runs.
    """
    if persona_llm:
        return persona_llm
    return persona_snapshot_from_settings()
