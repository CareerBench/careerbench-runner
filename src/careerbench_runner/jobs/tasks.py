"""Celery tasks for synthetic transcript generation."""
from __future__ import annotations

import asyncio
import logging

from celery import shared_task
from django.utils import timezone

from careerbench_runner.jobs.enums import TranscriptStatus
from careerbench_runner.jobs.models import Transcript
from careerbench_runner.jobs.services import JobStatusReconciler
from careerbench_runner.conversation.runner import ConversationRunner

logger = logging.getLogger(__name__)


# acks_late + reject_on_worker_lost: a conversation whose worker dies (OOM, deploy,
# container replacement) is redelivered instead of sitting in_progress forever. The
# redelivery does NOT restart the conversation: the session already opened on the
# advisor's side and wrote messages, so it is closed as failed/worker_lost and the
# job moves on.
@shared_task(bind=True, name="jobs.run_transcript", acks_late=True, reject_on_worker_lost=True)
def run_transcript(self, transcript_uuid: str) -> None:
    """Execute one synthetic transcript sub-job.

    Args:
        transcript_uuid: UUID string of the Transcript row.
    """
    transcript = Transcript.objects.select_related(
        "persona", "parent_job", "parent_job__target", "goal"
    ).get(uuid=transcript_uuid)
    if transcript.status in (TranscriptStatus.COMPLETED, TranscriptStatus.FAILED):
        # The worker died after the runner finished but before the ack: nothing to do.
        logger.info("Transcript %s redelivered after it finished (%s); leaving it", transcript_uuid, transcript.status)
        return
    if transcript.status != TranscriptStatus.PENDING:
        logger.warning(
            "Transcript %s redelivered while %s; closing as worker_lost",
            transcript_uuid, transcript.status,
        )
        Transcript.objects.filter(pk=transcript.pk).update(
            status=TranscriptStatus.FAILED,
            completion_reason="worker_lost",
            completed_at=timezone.now(),
        )
        transcript.refresh_from_db()
        JobStatusReconciler().reconcile(transcript)
        return
    Transcript.objects.filter(pk=transcript.pk).update(celery_task_id=self.request.id)
    try:
        asyncio.run(ConversationRunner(transcript).run())
    except Exception:
        logger.exception("Transcript %s failed", transcript_uuid)
        # The runner persists its own outcome before close() and client cleanup.
        # A failure there must not replace a completed transcript, or a specific
        # reason such as api_error, with this generic one.
        Transcript.objects.filter(pk=transcript.pk).exclude(
            status__in=(TranscriptStatus.COMPLETED, TranscriptStatus.FAILED)
        ).update(
            status=TranscriptStatus.FAILED,
            completion_reason="error",
            completed_at=timezone.now(),
        )
    finally:
        transcript.refresh_from_db()
        JobStatusReconciler().reconcile(transcript)


@shared_task(name="jobs.sweep_stuck")
def sweep_stuck() -> tuple[int, int]:
    """Beat: fail rows left in_progress by a task that is no longer running (jobs/sweeper.py)."""
    from careerbench_runner.jobs.sweeper import StuckWorkSweeper

    return StuckWorkSweeper().sweep()
