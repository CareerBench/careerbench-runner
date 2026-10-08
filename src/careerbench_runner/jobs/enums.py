"""Lifecycle states for jobs, transcripts and eval results."""
from __future__ import annotations

from django.db import models


class JobStatus(models.TextChoices):
    """Lifecycle states for top-level jobs."""

    PENDING = "pending", "Pending"
    IN_PROGRESS = "in_progress", "In Progress"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"
    PARTIAL = "partial", "Partial"


class TranscriptStatus(models.TextChoices):
    """Lifecycle states for transcript sub-jobs."""

    PENDING = "pending", "Pending"
    IN_PROGRESS = "in_progress", "In Progress"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"


class MessageRole(models.TextChoices):
    """Who wrote a transcript message: the synthetic learner or the advisor under test."""

    LEARNER = "learner", "Learner"
    ADVISOR = "advisor", "Advisor"


class EvalResultStatus(models.TextChoices):
    """Lifecycle states for eval panel results."""

    PENDING = "pending", "Pending"
    IN_PROGRESS = "in_progress", "In Progress"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"


class JudgeMode(models.TextChoices):
    """How an eval run reaches its judges: one call per pair now, or provider batches."""

    SYNC = "sync", "Synchronous"
    BATCH = "batch", "Batch API"


class JudgeBatchStage(models.TextChoices):
    """The two rounds of a batch-mode run: gate first, then judge what passed the gate."""

    APPLICABILITY = "applicability", "Applicability"
    JUDGE = "judge", "Judge"


class JudgeBatchStatus(models.TextChoices):
    OPEN = "open", "Open"
    ENDED = "ended", "Ended"
    CANCELED = "canceled", "Canceled"
    FAILED = "failed", "Failed"
