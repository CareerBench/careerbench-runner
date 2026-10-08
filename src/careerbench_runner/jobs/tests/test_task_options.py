"""Delivery guarantees for transcript generation."""
from __future__ import annotations

import uuid
from unittest.mock import patch

from django.test import TestCase

from careerbench_runner.jobs.enums import TranscriptStatus
from careerbench_runner.jobs.models import SyntheticJob, Transcript
from careerbench_runner.jobs.tasks import run_transcript
from careerbench_runner.content.models import Persona
from careerbench_runner.targets.models import Target


class RunTranscriptDeliveryTests(TestCase):
    def setUp(self) -> None:
        persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        target = Target.objects.create(name="t", interface="echo", url="https://x.test")
        self.job = SyntheticJob.objects.create(name="job", target=target)
        self.transcript = Transcript.objects.create(
            parent_job=self.job, persona=persona
        )

    def test_task_is_redelivered_when_its_worker_dies(self) -> None:
        self.assertTrue(run_transcript.acks_late)
        self.assertTrue(run_transcript.reject_on_worker_lost)

    def test_redelivery_closes_an_in_progress_transcript_instead_of_rerunning(self) -> None:
        # The first delivery got as far as marking it in_progress (the advisor session
        # registered, messages written) before the worker died.
        Transcript.objects.filter(pk=self.transcript.pk).update(status=TranscriptStatus.IN_PROGRESS)
        with patch("careerbench_runner.jobs.tasks.ConversationRunner") as executor:
            run_transcript.apply(args=[str(self.transcript.uuid)])
        executor.assert_not_called()
        self.transcript.refresh_from_db()
        self.assertEqual(self.transcript.status, TranscriptStatus.FAILED)
        self.assertEqual(self.transcript.completion_reason, "worker_lost")
        self.assertIsNotNone(self.transcript.completed_at)
        self.job.refresh_from_db()
        self.assertIn(self.job.status, ("failed", "partial", "completed"))

    def test_redelivery_after_the_transcript_finished_leaves_it_alone(self) -> None:
        # The worker died after the runner finalized the transcript but before the ack.
        for status, reason in ((TranscriptStatus.COMPLETED, "persona_satisfied"), (TranscriptStatus.FAILED, "api_error")):
            Transcript.objects.filter(pk=self.transcript.pk).update(status=status, completion_reason=reason)
            with patch("careerbench_runner.jobs.tasks.ConversationRunner") as executor:
                run_transcript.apply(args=[str(self.transcript.uuid)])
            executor.assert_not_called()
            self.transcript.refresh_from_db()
            self.assertEqual((self.transcript.status, self.transcript.completion_reason), (status, reason))

    def test_first_delivery_runs_the_executor(self) -> None:
        with patch("careerbench_runner.jobs.tasks.ConversationRunner") as executor, patch("careerbench_runner.jobs.tasks.asyncio.run"):
            run_transcript.apply(args=[str(self.transcript.uuid)])
        executor.assert_called_once()

    def test_failure_after_the_runner_finished_keeps_its_outcome(self) -> None:
        # close() or client cleanup raised after the runner had already persisted.
        for status, reason in (
            (TranscriptStatus.COMPLETED, "persona_satisfied"),
            (TranscriptStatus.FAILED, "api_error"),
        ):
            def finished_then_raised(_coro, status=status, reason=reason):
                Transcript.objects.filter(pk=self.transcript.pk).update(
                    status=status, completion_reason=reason
                )
                raise RuntimeError("close failed")

            Transcript.objects.filter(pk=self.transcript.pk).update(
                status=TranscriptStatus.PENDING, completion_reason=""
            )
            with patch("careerbench_runner.jobs.tasks.ConversationRunner"), \
                 patch("careerbench_runner.jobs.tasks.asyncio.run", side_effect=finished_then_raised):
                run_transcript.apply(args=[str(self.transcript.uuid)])
            self.transcript.refresh_from_db()
            self.assertEqual((self.transcript.status, self.transcript.completion_reason), (status, reason))

    def test_setup_failure_stamps_completed_at(self) -> None:
        with patch("careerbench_runner.jobs.tasks.ConversationRunner", side_effect=RuntimeError("boom")):
            run_transcript.apply(args=[str(self.transcript.uuid)])
        self.transcript.refresh_from_db()
        self.assertEqual(self.transcript.status, TranscriptStatus.FAILED)
        self.assertEqual(self.transcript.completion_reason, "error")
        self.assertIsNotNone(self.transcript.completed_at)
