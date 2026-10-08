"""Close work that is in progress in the database but no longer running anywhere.

A task that is hard-killed at ``CELERY_TASK_TIME_LIMIT``, or that loses its
database or broker mid-run, can leave its row in_progress with no message left to
redeliver it. Such rows never finish their job or eval run and count against the
admission cap forever. Beat runs ``jobs.sweep_stuck`` to fail them.

Only in_progress rows: a pending row may be waiting its turn in a long queue for
days. Batch-mode eval rows are left alone; they stay in_progress while their
provider batch is open, and ``evals.poll_batches`` owns them.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from careerbench_runner.jobs.enums import EvalResultStatus, JudgeMode, TranscriptStatus
from careerbench_runner.jobs.models import EvalResult, Transcript

logger = logging.getLogger(__name__)

# The Redis transport's default visibility timeout: a dead worker's message is
# redelivered after it, and the task itself closes the row as worker_lost.
REDELIVERY_S = 3600


def stuck_before():
    """Nothing live started before this: hard kill, then the redelivery window."""
    return timezone.now() - timedelta(seconds=settings.CELERY_TASK_TIME_LIMIT + REDELIVERY_S)


def stuck_transcripts(cutoff) -> Q:
    """Transcripts no task can still be running (also excluded by jobs/admission.py)."""
    return Q(status=TranscriptStatus.IN_PROGRESS, updated_at__lt=cutoff)


def stuck_eval_rows(cutoff) -> Q:
    """Sync-mode eval rows no task can still be running (also excluded by jobs/admission.py)."""
    return Q(status=EvalResultStatus.IN_PROGRESS, eval_run__judge_mode=JudgeMode.SYNC, updated_at__lt=cutoff)


class StuckWorkSweeper:
    """Fails transcripts and sync eval rows that sat in_progress past any live task."""

    def sweep(self) -> tuple[int, int]:
        """Returns (transcripts, eval rows) failed."""
        from careerbench_runner.evals.services import EvalRunReconciler
        from careerbench_runner.jobs.services import JobStatusReconciler

        cutoff = stuck_before()
        now = timezone.now()

        transcripts = Transcript.objects.filter(stuck_transcripts(cutoff))
        job_ids = set(transcripts.values_list("parent_job_id", flat=True))
        swept_transcripts = transcripts.update(
            status=TranscriptStatus.FAILED, completion_reason="stuck", completed_at=now
        )
        for job_id in job_ids:
            JobStatusReconciler().reconcile(Transcript.objects.filter(parent_job_id=job_id).first())

        rows = EvalResult.objects.filter(stuck_eval_rows(cutoff))
        run_ids = set(rows.values_list("eval_run_id", flat=True))
        swept_rows = rows.update(
            status=EvalResultStatus.FAILED, error=True, passed=None, completion_reason="stuck", completed_at=now
        )
        for run_id in run_ids:
            EvalRunReconciler().reconcile_run(run_id)

        if swept_transcripts or swept_rows:
            logger.warning("Swept stuck work: %d transcripts, %d eval rows", swept_transcripts, swept_rows)
        return swept_transcripts, swept_rows
