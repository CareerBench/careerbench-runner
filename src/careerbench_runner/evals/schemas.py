"""Pydantic schemas for eval API and structured judge outputs."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from ninja import Field, Schema
from pydantic import BaseModel, field_validator, model_serializer, model_validator

from django.conf import settings

from careerbench_runner.conf import anthropic_provider


_ANTHROPIC_EFFORTS = {"low", "medium", "high"}


def optional_anthropic_provider(value: str | None) -> str | None:
    """Validator for an optional provider CareerBench runs itself: None or anthropic."""
    if value is None or not value.strip():
        return None
    return anthropic_provider(value)


class JudgeSpecSchema(Schema):
    provider: str = Field(
        ...,
        description="'anthropic', or 'openai' or 'vertexai' as an optional additional judge next to an anthropic one",
    )
    model_identifier: str
    effort: str | None = Field(
        None,
        description=(
            "Anthropic adaptive thinking effort (low, medium, high). "
            "Omit to use ANTHROPIC_THINKING_EFFORT. OpenAI and Vertex AI judges must omit it."
        ),
    )

    @field_validator("provider")
    @classmethod
    def normalize_provider(cls, value: str) -> str:
        provider = value.strip().lower()
        if provider not in {"anthropic", "openai", "vertexai"}:
            raise ValueError("provider must be 'anthropic', 'openai' or 'vertexai'")
        if provider == "vertexai" and not settings.VERTEXAI_JUDGES_ENABLED:
            raise ValueError("vertexai judges are disabled (VERTEXAI_JUDGES_ENABLED)")
        return provider

    @field_validator("effort")
    @classmethod
    def normalize_effort(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        effort = value.strip().lower()
        if effort not in _ANTHROPIC_EFFORTS:
            raise ValueError("effort must be 'low', 'medium', or 'high'")
        return effort

    @model_validator(mode="after")
    def effort_only_for_anthropic(self):
        if self.effort and self.provider != "anthropic":
            raise ValueError("effort is only valid for anthropic judges")
        return self

    @model_serializer(mode="wrap")
    def omit_unset_effort(self, handler):
        data = handler(self)
        if not data.get("effort"):
            data.pop("effort", None)
        return data


class EvalRunSubmissionSchema(Schema):
    eval_run_name: str
    synthetic_job_id: uuid.UUID
    eval_ids: list[uuid.UUID] | None = Field(
        None,
        description=(
            "Content-repo eval ids to run. Omit, null, or empty list = all "
            "published evals."
        ),
    )
    transcript_uuids: list[uuid.UUID] | None = None
    judges: list[JudgeSpecSchema] | None = Field(
        None,
        description=(
            "Override panel for every eval: one model per provider; must include an anthropic "
            "judge, openai and vertexai are optional additional ones. Omit = JUDGE_PANEL."
        ),
    )
    judge_source: Literal["configured", "override"] | None = Field(
        None,
        description=(
            "configured: an eval with its own judge_config (single, majority vote or panel) is scored "
            "by it, and evals without one by JUDGE_PANEL. override: `judges` (or JUDGE_PANEL) scores "
            "every eval. Omit = override when `judges` is set, else configured."
        ),
    )
    include_drafts: bool = Field(
        False,
        description="Also run proposed evals (with eval_ids omitted), or accept proposed eval ids in eval_ids.",
    )
    applicability_model: str | None = None
    applicability_provider: str | None = Field(None, description="anthropic only")

    _applicability_provider = field_validator("applicability_provider")(
        optional_anthropic_provider
    )
    judge_mode: Literal["sync", "batch"] | None = Field(
        None,
        description=(
            "sync: one judge call per pair as it is dispatched (minutes, full price). "
            "batch: provider Batch API, one batch per provider and model per stage, polled "
            "by beat (up to a day, usually well under an hour, half price, separate limits). "
            "Default: the deployment's JUDGE_MODE."
        ),
    )


class SkippedEvalSchema(Schema):
    slug: str
    reason: str


class EvalRunAcceptedSchema(Schema):
    eval_run_id: uuid.UUID
    status: str
    judge_mode: str
    created_at: datetime
    transcripts_total: int
    evals_total: int
    judges_total: int = Field(..., description="The most judge calls any one conversation × eval pair makes.")
    tasks_total: int
    judge_source: str = "override"
    skipped_evals: list[SkippedEvalSchema] = Field(
        default_factory=list,
        description="Published evals left out of this run because this deployment can't run them (e.g. tool server not configured).",
    )


class EvalResultItemSchema(Schema):
    uuid: uuid.UUID
    transcript_uuid: uuid.UUID
    eval_id: uuid.UUID
    eval_slug: str
    eval_tree: str
    judge_provider: str | None = None
    judge_model: str | None = None
    vote_index: int = 0
    status: str
    applicable: bool
    applicability_reasoning: str | None = None
    passed: bool | None = None
    error: bool = False
    reasoning: str | None = None
    tool_calls: list[dict[str, Any]] = Field(
        default_factory=list, description="Evals declared as steps: MCP tool calls this judge slot's steps made: {step, server, tool, input, result, is_error}"
    )
    details: dict[str, Any] = Field(
        default_factory=dict, description="Evals declared as steps: every step's status, output, error and usage"
    )
    applicability_prompt_tokens: int = 0
    applicability_cached_tokens: int = 0
    applicability_completion_tokens: int = 0
    applicability_reasoning_tokens: int = 0
    judge_prompt_tokens: int = 0
    judge_cached_tokens: int = 0
    judge_completion_tokens: int = 0
    judge_reasoning_tokens: int = 0
    cache_write_tokens: dict[str, dict[str, int]] = Field(
        default_factory=dict,
        description='Prompt-cache writes counted inside the prompt-token fields, per stage and TTL: {"judge": {"5m": n, "1h": n}}',
    )
    created_at: datetime
    completed_at: datetime | None = None


class EvalRunTotalsSchema(Schema):
    tasks_total: int
    tasks_pending: int
    tasks_completed: int
    passed: int
    failed: int
    not_applicable: int
    errors: int


class JudgeBatchSchema(Schema):
    """One provider batch of a batch-mode run (a stage, a provider, a model, an attempt)."""

    batch_id: uuid.UUID
    provider: str
    model: str
    stage: str
    attempt: int
    provider_batch_id: str | None = None
    status: str
    requests_total: int
    requests_succeeded: int
    requests_errored: int
    requests_expired: int
    requests_canceled: int
    submitted_at: datetime | None = None
    ended_at: datetime | None = None
    error: str | None = None


class EvalRunCancelSchema(Schema):
    eval_run_id: uuid.UUID
    status: str
    results_canceled: int
    batches_canceled: int


class EvalRunListItemSchema(Schema):
    eval_run_id: uuid.UUID
    eval_run_name: str
    status: str
    synthetic_job_id: uuid.UUID
    commit_hash: str | None = None
    judges: list[JudgeSpecSchema]
    judge_mode: str = "sync"
    applicability_model: str
    created_at: datetime
    completed_at: datetime | None = None
    totals: EvalRunTotalsSchema


class PaginatedEvalRunsSchema(Schema):
    page: int
    page_size: int
    total: int
    items: list[EvalRunListItemSchema]


class PaginatedEvalResultsSchema(Schema):
    page: int
    page_size: int
    total: int
    items: list[EvalResultItemSchema]


class EvalRunRetrievalSchema(Schema):
    eval_run_id: uuid.UUID
    status: str
    eval_run_name: str
    synthetic_job_id: uuid.UUID
    commit_hash: str | None = None
    judges: list[JudgeSpecSchema]
    judge_mode: str = "sync"
    applicability_model: str
    tool_servers: dict[str, str] = Field(
        default_factory=dict, description="URL of each tool server the run's evals called, as bound at submission"
    )
    created_at: datetime
    completed_at: datetime | None = None
    totals: EvalRunTotalsSchema
    batches: list[JudgeBatchSchema] = Field(default_factory=list, description="Batch-mode runs: one per provider, model, stage and attempt")
    results: PaginatedEvalResultsSchema


# --- Structured LLM response models (content-repo contracts) ---


class ApplicabilityVerdict(BaseModel):
    applicable: bool
    reasoning: str = Field(min_length=1)


class JudgeVerdict(BaseModel):
    passed: bool
    reasoning: str = Field(min_length=1)
