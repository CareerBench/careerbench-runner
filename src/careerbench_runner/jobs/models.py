"""Job and transcript ORM models."""
from __future__ import annotations

from django.conf import settings
from django.db import models

from careerbench_runner.jobs.enums import JudgeBatchStage, JudgeBatchStatus, JudgeMode, EvalResultStatus, JobStatus, MessageRole, TranscriptStatus
from careerbench_runner.core.models import AbstractJob, AbstractMetricsModel, AbstractSubJob, TimestampedModel, UUIDModel


class JobQuerySet(models.QuerySet):
    """Custom queries for SyntheticJob."""

    def active(self) -> JobQuerySet:
        return self.filter(status__in=[JobStatus.PENDING, JobStatus.IN_PROGRESS])


class JobManager(models.Manager.from_queryset(JobQuerySet)):
    """Manager exposing JobQuerySet methods."""


class SyntheticJob(AbstractJob):
    """Top-level batch job containing one or more transcripts."""

    target_options = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Per-job knobs for the target, validated by its interface "
            "(an interface documents the options it accepts; most accept none)."
        ),
    )
    persona_llm = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "Persona roleplay LLM snapshot: "
            "{provider, model_identifier, temperature}."
        ),
    )
    auto_evaluate = models.BooleanField(
        default=True,
        help_text=(
            "Run evals automatically once generation finishes (an eval run with "
            "the job's eval_spec, or the deployment defaults when that is empty, "
            "plus whatever the installed checks apps hook onto job completion). "
            "False = manual: trigger evals yourself via POST /api/evaluate-job."
        ),
    )
    eval_spec = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "Optional eval-run knobs captured at job creation: judges, eval_ids, "
            "applicability_model, applicability_provider, judge_mode. Auto-eval "
            "and a later evaluate-job that omits those fields use this."
        ),
    )
    generation_spec = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "How the transcripts were chosen and capped: sample_size, seed and "
            "pairs_available when sampled, and max_turns. Null on jobs created before sampling existed."
        ),
    )
    target = models.ForeignKey(
        "targets.Target",
        on_delete=models.PROTECT,
        related_name="jobs",
        help_text="Advisor endpoint every transcript in this job talks to.",
    )

    objects = JobManager()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.name or str(self.uuid)[:8]

    @property
    def max_messages(self) -> int:
        """Messages (both sides) before a transcript stops: 2 × max_turns, else the deployment default."""
        spec = self.generation_spec or {}
        max_turns = spec.get("max_turns")
        if max_turns:
            return 2 * int(max_turns)
        return settings.MAX_MESSAGES_PER_TRANSCRIPT


class TranscriptQuerySet(models.QuerySet):
    """Custom queries for Transcript."""

    def terminal(self) -> TranscriptQuerySet:
        return self.filter(
            status__in=[TranscriptStatus.COMPLETED, TranscriptStatus.FAILED]
        )

    def incomplete(self) -> TranscriptQuerySet:
        return self.filter(
            status__in=[
                TranscriptStatus.PENDING,
                TranscriptStatus.IN_PROGRESS,
                TranscriptStatus.FAILED,
            ]
        )


class TranscriptManager(models.Manager.from_queryset(TranscriptQuerySet)):
    """Manager exposing TranscriptQuerySet methods."""


class Transcript(AbstractSubJob, AbstractMetricsModel):
    """One synthetic conversation (sub-job)."""

    parent_job = models.ForeignKey(
        SyntheticJob, on_delete=models.CASCADE, related_name="transcripts"
    )
    persona = models.ForeignKey(
        "content.Persona", on_delete=models.PROTECT, related_name="transcripts"
    )
    goal = models.ForeignKey(
        "content.GoalDefinition",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="transcripts",
    )
    goal_tree = models.CharField(max_length=64, blank=True, default="")
    persona_tree = models.CharField(max_length=64, blank=True, default="")
    session_ref = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Identifiers the target session wrote for this conversation "
            "(an advisor-side user, chat or activity id; an agent session id)."
        ),
    )
    message_count = models.IntegerField(default=0)
    # Learner (persona LLM) usage; advisor metrics stay on AbstractMetricsModel fields.
    persona_prompt_tokens = models.IntegerField(default=0)
    persona_completion_tokens = models.IntegerField(default=0)
    persona_cached_tokens = models.IntegerField(default=0)
    persona_reasoning_tokens = models.IntegerField(default=0)
    persona_total_cost = models.FloatField(
        blank=True,
        default=0.0,
        null=True,
        help_text="Learner spend in USD; null when the learner ran but its usage was never recorded.",
    )
    # Prompt-cache writes are billed above the input rate (1.25x for 5m, 2x for 1h), so the part of
    # each side's prompt tokens that were writes is kept here to re-derive exact dollars later.
    cache_write_tokens = models.JSONField(
        default=dict,
        blank=True,
        help_text='Prompt-cache writes inside the prompt-token columns: {"persona": {"5m": n, "1h": n}, "advisor": {"5m": n, "1h": n}}.',
    )

    objects = TranscriptManager()

    class Meta:
        ordering = ["created_at"]

    def __str__(self) -> str:
        persona = getattr(self.persona, "slug", None) or "persona"
        return f"{persona} · {self.status} · {str(self.uuid)[:8]}"


class Message(UUIDModel, TimestampedModel):
    """A single message in a transcript."""

    transcript = models.ForeignKey(
        Transcript, on_delete=models.CASCADE, related_name="messages"
    )
    type = models.CharField(max_length=16, choices=MessageRole.choices)
    text_content = models.TextField()
    sequence_number = models.IntegerField()
    # True for turns where the advisor answered with an error (and the learner
    # message that provoked it). Kept for admin highlighting; evals skip these rows.
    is_error = models.BooleanField(default=False)

    class Meta:
        ordering = ["sequence_number"]
        indexes = [models.Index(fields=["transcript", "sequence_number"])]

    def __str__(self) -> str:
        return f"{self.type}#{self.sequence_number}"


class TranscriptEvent(TimestampedModel):
    """Non-conversational event inside an advisor turn (MCP targets).

    Tool calls, tool results, thinking and SDK system messages live here, not in
    ``Message``, so ``message_count``, the persona history, the eval transcript
    rendering and the Explorer keep seeing exactly two conversational types.
    """

    transcript = models.ForeignKey(
        Transcript, on_delete=models.CASCADE, related_name="events"
    )
    message_uuid = models.UUIDField(
        null=True, blank=True, help_text="The advisor message of the turn this event belongs to."
    )
    sequence_number = models.IntegerField()
    kind = models.CharField(max_length=16)  # tool_use | tool_result | thinking | system
    name = models.CharField(max_length=255, blank=True, default="")
    payload = models.JSONField(default=dict, blank=True)
    is_error = models.BooleanField(default=False)

    class Meta:
        ordering = ["sequence_number"]
        indexes = [models.Index(fields=["transcript", "sequence_number"])]

    def __str__(self) -> str:
        return f"{self.kind}:{self.name or '-'}#{self.sequence_number}"


class TranscriptMetadata(TimestampedModel):
    """Per-assistant-message latency and token metadata."""

    transcript = models.ForeignKey(
        Transcript, on_delete=models.CASCADE, related_name="metadata_rows"
    )
    message_uuid = models.UUIDField()
    ttft_ms = models.FloatField(null=True, blank=True)
    total_duration_ms = models.FloatField(default=0.0)
    content_chunks = models.IntegerField(default=0)
    tokens_detail = models.JSONField(null=True, blank=True)

    def __str__(self) -> str:
        return f"Meta {self.message_uuid}"


class EvalRunQuerySet(models.QuerySet):
    def active(self) -> EvalRunQuerySet:
        return self.filter(status__in=[JobStatus.PENDING, JobStatus.IN_PROGRESS])


class EvalRunManager(models.Manager.from_queryset(EvalRunQuerySet)):
    pass


class EvalRun(AbstractJob):
    """One scoring pass over a SyntheticJob with a judge panel."""

    synthetic_job = models.ForeignKey(
        SyntheticJob,
        on_delete=models.CASCADE,
        related_name="eval_runs",
    )
    commit_hash = models.CharField(max_length=64, blank=True, default="")
    applicability_model = models.CharField(max_length=255, blank=True, default="")
    judges = models.JSONField(
        default=list,
        help_text=(
            "Panel snapshot: list of {provider, model_identifier} plus "
            "optional Anthropic effort."
        ),
    )
    judge_mode = models.CharField(
        max_length=16,
        choices=JudgeMode.choices,
        default=JudgeMode.SYNC,
        help_text="sync: one call per pair as it is dispatched; batch: provider batches polled by beat.",
    )
    judge_source = models.CharField(
        max_length=16,
        choices=[("configured", "Each eval's own judges"), ("override", "One panel for every eval")],
        default="override",
        help_text=(
            "configured: an eval with a judge_config is scored by it (eval_judges), the rest by `judges`. "
            "override: `judges` scores every eval."
        ),
    )
    eval_judges = models.JSONField(
        default=dict,
        blank=True,
        help_text="Judge slots per eval content id, resolved from each eval's judge_config at submission.",
    )
    gate_slots = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Applicability slots per eval content id, resolved at submission from the judge_config in each "
            "eval's applicability.md (configured runs only); other gates run on `applicability_model`."
        ),
    )
    costs_incomplete = models.BooleanField(
        default=False,
        help_text=(
            "Started before gate and judge usage were recorded separately: panel gates and synchronous "
            "calls weren't recorded, so the run's grading cost undercounts."
        ),
    )
    tool_servers = models.JSONField(
        default=dict,
        blank=True,
        help_text="URL of each tool server the run's evals call, bound at submission ({name: url}; never a token).",
    )

    objects = EvalRunManager()

    class Meta:
        db_table = "evals_evalrun"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.name or str(self.uuid)[:8]


class JudgeBatch(UUIDModel, TimestampedModel):
    """One provider batch of a batch-mode eval run.

    One row per provider, model and stage (chunked at the provider's limits, so a
    big run may have several per stage). ``attempt`` 2 is the follow-up batch that
    resubmits requests the provider failed or expired the first time.
    """

    eval_run = models.ForeignKey(EvalRun, on_delete=models.CASCADE, related_name="batches")
    provider = models.CharField(max_length=64)
    model = models.CharField(max_length=255)
    stage = models.CharField(max_length=16, choices=JudgeBatchStage.choices)
    attempt = models.PositiveSmallIntegerField(default=1)
    provider_batch_id = models.CharField(max_length=255, blank=True, default="", db_index=True)
    status = models.CharField(max_length=16, choices=JudgeBatchStatus.choices, default=JudgeBatchStatus.OPEN, db_index=True)
    requests_total = models.IntegerField(default=0)
    requests_succeeded = models.IntegerField(default=0)
    requests_errored = models.IntegerField(default=0)
    requests_expired = models.IntegerField(default=0)
    requests_canceled = models.IntegerField(default=0)
    submitted_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True, default="")

    class Meta:
        db_table = "evals_judgebatch"
        ordering = ["created_at"]
        verbose_name_plural = "judge batches"

    def __str__(self) -> str:
        return f"{self.stage} {self.provider}/{self.model} #{self.attempt} ({self.status})"


class EvalResult(AbstractSubJob):
    """One transcript × eval × judge (or a not-applicable stub without a judge)."""

    eval_run = models.ForeignKey(
        EvalRun, on_delete=models.CASCADE, related_name="results"
    )
    transcript = models.ForeignKey(
        Transcript, on_delete=models.CASCADE, related_name="eval_results"
    )
    eval_definition = models.ForeignKey(
        "content.EvalDefinition", on_delete=models.PROTECT, related_name="results"
    )
    eval_tree = models.CharField(max_length=64)
    judge_provider = models.CharField(max_length=64, blank=True, default="")
    judge_model = models.CharField(max_length=255, blank=True, default="")
    vote_index = models.PositiveSmallIntegerField(
        default=0, help_text="Tells repeated votes by the same judge model on one pair apart."
    )
    effort = models.CharField(
        max_length=16, blank=True, default="", help_text="The judge's thinking effort; empty: the client default."
    )
    applicable = models.BooleanField(default=True)
    applicability_reasoning = models.TextField(blank=True, default="")
    passed = models.BooleanField(
        null=True,
        blank=True,
        help_text="True/False when applicable and judged; null if N/A or error.",
    )
    error = models.BooleanField(default=False)
    reasoning = models.TextField(blank=True, default="")
    tool_calls = models.JSONField(
        default=list, blank=True, help_text="An eval declared as steps: its steps' MCP tool calls: [{step, server, tool, input, result, is_error}]."
    )
    details = models.JSONField(
        default=dict, blank=True, help_text="An eval declared as steps: each step's status, output, error and usage."
    )
    # Prompt columns are non-cached input; cache reads are billed at a lower rate, so they're kept apart.
    applicability_prompt_tokens = models.IntegerField(default=0)
    applicability_cached_tokens = models.IntegerField(default=0)
    applicability_completion_tokens = models.IntegerField(default=0)
    applicability_reasoning_tokens = models.IntegerField(default=0)
    judge_prompt_tokens = models.IntegerField(default=0)
    judge_cached_tokens = models.IntegerField(default=0)
    judge_completion_tokens = models.IntegerField(default=0)
    judge_reasoning_tokens = models.IntegerField(default=0)
    # Prompt-cache writes are billed above the input rate (1.25x for 5m, 2x for 1h), so the part of
    # each stage's prompt tokens that were writes is kept here to re-derive exact dollars.
    cache_write_tokens = models.JSONField(
        default=dict,
        blank=True,
        help_text='Prompt-cache writes inside the prompt-token columns: {"judge": {"5m": n, "1h": n}, ...}.',
    )
    # A panel gate's votes run on different models, so its dollars can't be re-derived from the
    # summed tokens above; each vote is priced on its own model when it's recorded.
    applicability_cost = models.FloatField(default=0.0)
    total_cost = models.FloatField(default=0.0)

    status = models.CharField(
        max_length=32,
        choices=EvalResultStatus.choices,
        default=EvalResultStatus.PENDING,
        db_index=True,
    )

    class Meta:
        db_table = "evals_evalresult"
        ordering = ["created_at"]
        indexes = [
            models.Index(
                fields=["eval_run", "status"],
                name="evals_evalt_eval_ru_status_idx",
            ),
            models.Index(
                fields=["transcript", "eval_definition"],
                name="evals_evalr_transcr_eval_idx",
            ),
        ]

    def __str__(self) -> str:
        slug = getattr(self.eval_definition, "slug", "?")
        return f"{slug} · {self.status}"
