"""Pydantic schemas for synthetic job API."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from ninja import Field, Schema
from pydantic import field_validator

from careerbench_runner.conf import persona_effort, persona_provider
from careerbench_runner.targets.schemas import TargetRefSchema
from careerbench_runner.evals.schemas import JudgeSpecSchema, optional_anthropic_provider


class PersonaLLMSchema(Schema):
    """Persona roleplay LLM for one job; omit to use the deployment's PERSONA_* settings."""

    provider: str = Field(..., description="'anthropic', or 'openrouter' with an OpenRouter model id")
    model_identifier: str = Field(..., min_length=1, description="Model that plays the learner")
    temperature: float = Field(0.7, ge=0.0, le=2.0, description="Persona sampling temperature")
    effort: str | None = Field(
        None,
        description=(
            "Reasoning effort: 'low', 'medium', 'high', or 'none' for no reasoning. Omit to use "
            "ANTHROPIC_THINKING_TYPE / ANTHROPIC_THINKING_EFFORT; the job stores the effort it ran with."
        ),
    )

    _provider = field_validator("provider")(persona_provider)

    @field_validator("effort")
    @classmethod
    def _effort(cls, value: str | None) -> str | None:
        return None if value is None or value == "" else persona_effort(value)


class JobSubmissionSchema(Schema):
    """Submit a batch synthetic data generation job.

    Expands to one transcript per ``persona_id × goal_id × multiplier``, or per sampled
    pair × ``multiplier`` when ``sample_size`` is set.
    Persona ids may be service UUIDs or content-repo ``content_id`` values.
    Goal ids are content-repo action ids (must be loaded via ``just load-content``).

    Omit, null, or ``[]`` for ``persona_ids`` / ``goal_ids`` to use **all**
    loaded personas / published goals (same convention as eval ``eval_ids``).
    """

    job_name: str
    persona_ids: list[uuid.UUID] | None = Field(
        None,
        description=(
            "Persona service UUIDs and/or content_ids. "
            "Omit, null, or empty list = all loaded personas."
        ),
    )
    goal_ids: list[uuid.UUID] | None = Field(
        None,
        description=(
            "Goal content_ids from eval-persona-goal-content. "
            "Omit, null, or empty list = all published goals."
        ),
    )
    multiplier: int = Field(1, ge=1, description="Repeat each persona×goal pair")
    sample_size: int | None = Field(
        None,
        ge=1,
        description=(
            "Run a random sample of this many persona×goal pairs instead of every pair "
            "(applied before multiplier). Omit = every pair."
        ),
    )
    seed: int | None = Field(
        None,
        description=(
            "Seed for sample_size, so the same seed and pools pick the same pairs. "
            "Omit with sample_size set = a random seed, stored on the job's generation_spec."
        ),
    )
    max_turns: int | None = Field(
        None,
        ge=1,
        le=50,
        description=(
            "Learner turns before a conversation stops (each turn is a learner message and "
            "the advisor's reply). Omit = MAX_MESSAGES_PER_TRANSCRIPT / 2."
        ),
    )
    target_id: uuid.UUID | None = Field(
        None,
        description=(
            "Advisor target uuid (see GET /api/targets). Omit for the deployment's "
            "default target, if its default interface defines one."
        ),
    )
    target_options: dict[str, Any] | None = Field(
        None,
        description=(
            "Per-job knobs in the target interface's shape, validated by it. "
            "GET /api/targets/interfaces describes each interface's options; most accept none."
        ),
    )
    persona_llm: PersonaLLMSchema | None = Field(
        None,
        description=(
            "Persona roleplay LLM for this job, same shape as the eval-run judges "
            "spec: {provider, model_identifier, temperature}. Omit for the "
            "deployment's PERSONA_* settings. Stored on the job's persona_llm "
            "snapshot either way."
        ),
    )
    auto_evaluate: bool = Field(
        True,
        description=(
            "Run evals automatically once generation finishes, using this "
            "payload's judges / eval_ids / applicability / judge_mode when "
            "set (else the deployment defaults), plus whatever the installed "
            "checks apps hook onto job completion. False = manual: run "
            "POST /api/evaluate-job yourself when the job is done; omitted "
            "eval fields still fall back to this job's stored snapshot."
        ),
    )
    eval_ids: list[uuid.UUID] | None = Field(
        None,
        description=(
            "Content-repo eval ids for the auto-eval run. Omit, null, or empty "
            "list = all published evals."
        ),
    )
    judges: list[JudgeSpecSchema] | None = Field(
        None,
        description=(
            "Judge panel for the auto-eval run, one model per provider. Each "
            "entry is {provider, model_identifier} plus optional effort "
            "(Anthropic only: low, medium, high). Must include an anthropic "
            "judge; openai and vertexai are optional additional ones. Omit = JUDGE_PANEL."
        ),
    )
    applicability_model: str | None = Field(
        None,
        description="Applicability-gate model. Omit = APPLICABILITY_LLM.",
    )
    applicability_provider: str | None = Field(
        None,
        description="Applicability-gate provider, anthropic only. Omit = APPLICABILITY_LLM_PROVIDER.",
    )
    judge_mode: Literal["sync", "batch"] | None = Field(
        None,
        description=(
            "sync: one judge call per pair as it is dispatched. batch: provider "
            "Batch API, polled by beat. Omit = JUDGE_MODE."
        ),
    )

    _applicability_provider = field_validator("applicability_provider")(
        optional_anthropic_provider
    )


class JobResumeSchema(Schema):
    """Resume incomplete transcripts on an existing synthetic job."""

    synthetic_job_id: uuid.UUID


class JobAcceptedSchema(Schema):
    synthetic_job_id: uuid.UUID
    status: str
    created_at: datetime
    transcripts_total: int
    target: TargetRefSchema | None = None
    target_options: dict[str, Any] = Field(default_factory=dict)
    auto_evaluate: bool = True
    eval_spec: dict[str, Any] | None = Field(
        None,
        description="Eval knobs captured at job creation; null when the payload omitted them.",
    )
    generation_spec: dict[str, Any] | None = Field(
        None,
        description="sample_size, seed and pairs_available when the pairs were sampled, and max_turns; null when neither was set.",
    )


class JobResumeAcceptedSchema(Schema):
    synthetic_job_id: uuid.UUID
    status: str
    transcripts_reset: int
    transcripts_total: int


class MessageItemSchema(Schema):
    uuid: uuid.UUID
    type: str
    text_content: str
    sequence_number: int
    created_at: datetime


class TranscriptEventSchema(Schema):
    sequence_number: int
    kind: str
    name: str | None = None
    message_uuid: uuid.UUID | None = None
    is_error: bool = False
    payload: dict[str, Any]


class TranscriptMetricsSchema(Schema):
    message_count: int
    avg_ttft_ms: float | None = None
    prompt_tokens: int
    completion_tokens: int
    persona_prompt_tokens: int = 0
    persona_completion_tokens: int = 0
    persona_cached_tokens: int = 0
    persona_reasoning_tokens: int = 0


class TranscriptItemSchema(Schema):
    transcript_uuid: uuid.UUID
    synthetic_job_id: uuid.UUID | None = None
    persona_uuid: uuid.UUID
    goal_id: uuid.UUID | None = None
    session_ref: dict[str, Any] = Field(
        default_factory=dict,
        description="What the target session recorded for this conversation (advisor-side user, chat or session ids)",
    )
    status: str
    completion_reason: str | None = None
    metrics: TranscriptMetricsSchema | None = None
    messages: list[MessageItemSchema] | None = None
    events: list[TranscriptEventSchema] | None = None


class JobTotalsSchema(Schema):
    transcripts_total: int
    transcripts_pending: int
    transcripts_in_progress: int
    transcripts_completed: int
    transcripts_failed: int


class JobMetricsSchema(Schema):
    message_count: int
    avg_ttft_ms: float | None = None
    prompt_tokens: int
    completion_tokens: int
    persona_prompt_tokens: int = 0
    persona_completion_tokens: int = 0
    persona_cached_tokens: int = 0
    persona_reasoning_tokens: int = 0


class PaginatedTranscriptsSchema(Schema):
    page: int
    page_size: int
    total: int
    items: list[TranscriptItemSchema]


class JobListItemSchema(Schema):
    synthetic_job_id: uuid.UUID
    job_name: str
    status: str
    created_at: datetime
    completed_at: datetime | None = None
    target: TargetRefSchema | None = None
    target_options: dict[str, Any] = Field(default_factory=dict)
    totals: JobTotalsSchema


class PaginatedJobsSchema(Schema):
    page: int
    page_size: int
    total: int
    items: list[JobListItemSchema]


class JobRetrievalSchema(Schema):
    synthetic_job_id: uuid.UUID
    status: str
    job_name: str
    created_at: datetime
    completed_at: datetime | None = None
    target: TargetRefSchema | None = None
    target_options: dict[str, Any] = Field(default_factory=dict)
    auto_evaluate: bool = True
    eval_spec: dict[str, Any] | None = Field(
        None,
        description="Eval knobs captured at job creation; null when the payload omitted them.",
    )
    generation_spec: dict[str, Any] | None = Field(
        None,
        description="sample_size, seed and pairs_available when the pairs were sampled, and max_turns; null when neither was set.",
    )
    totals: JobTotalsSchema
    metrics: JobMetricsSchema | None = None
    transcripts: PaginatedTranscriptsSchema
