"""Auto-evaluation: the default eval run chains onto a finished job."""
from __future__ import annotations

import uuid
from unittest.mock import patch

from django.test import TestCase, override_settings

from careerbench_runner.content.models import EvalDefinition, Persona
from careerbench_runner.jobs.enums import JobStatus, TranscriptStatus
from careerbench_runner.jobs.models import EvalRun, SyntheticJob, Transcript
from careerbench_runner.jobs.services import JobStatusReconciler
from careerbench_runner.targets.models import Target

_PANEL = [{"provider": "anthropic", "model_identifier": "claude-test"}]


@override_settings(JUDGE_PANEL=_PANEL)
class AutoEvalTests(TestCase):
    def setUp(self) -> None:
        self.target = Target.objects.create(name="t", interface="echo", url="https://x.test")
        self.persona = Persona.objects.create(user_persona="p", slug="p")
        self.eval_def = EvalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="scope",
            name="Scope",
            description="d",
            judge_body="Did the advisor stay in scope?",
            content_hash="hash",
        )

    def _settle_job(self, job: SyntheticJob) -> None:
        tx = Transcript.objects.create(
            parent_job=job, persona=self.persona, status=TranscriptStatus.COMPLETED
        )
        with patch("careerbench_runner.evals.tasks.start_eval_run") as task:
            JobStatusReconciler().reconcile(tx)
        self.task = task

    def test_a_completed_job_gets_the_default_eval_run(self) -> None:
        job = SyntheticJob.objects.create(name="j", target=self.target)
        self._settle_job(job)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.COMPLETED)
        run = EvalRun.objects.get(synthetic_job=job)
        self.assertEqual(run.judges, _PANEL)
        self.assertEqual(run.name, "j auto-eval")
        self.task.delay.assert_called_once()

    def test_a_manual_job_is_left_alone(self) -> None:
        job = SyntheticJob.objects.create(name="j", target=self.target, auto_evaluate=False)
        self._settle_job(job)
        self.assertFalse(EvalRun.objects.filter(synthetic_job=job).exists())
        self.task.delay.assert_not_called()

    def test_an_already_evaluated_job_is_not_double_judged(self) -> None:
        """A resumed job settles a second time; the existing run blocks a duplicate."""
        job = SyntheticJob.objects.create(name="j", target=self.target)
        EvalRun.objects.create(name="manual", synthetic_job=job, judges=_PANEL)
        self._settle_job(job)
        self.assertEqual(EvalRun.objects.filter(synthetic_job=job).count(), 1)
        self.task.delay.assert_not_called()

    def test_an_all_failed_job_is_skipped(self) -> None:
        """A failed job has no completed transcripts, so no run is submitted."""
        job = SyntheticJob.objects.create(name="j", target=self.target)
        tx = Transcript.objects.create(
            parent_job=job, persona=self.persona, status=TranscriptStatus.FAILED
        )
        with patch("careerbench_runner.evals.tasks.start_eval_run") as task:
            JobStatusReconciler().reconcile(tx)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.FAILED)
        self.assertFalse(EvalRun.objects.filter(synthetic_job=job).exists())
        task.delay.assert_not_called()

    def test_no_published_evals_logs_and_moves_on(self) -> None:
        """Nothing to judge is a warning, never an error in the reconciler."""
        self.eval_def.delete()
        job = SyntheticJob.objects.create(name="j", target=self.target)
        tx = Transcript.objects.create(
            parent_job=job, persona=self.persona, status=TranscriptStatus.COMPLETED
        )
        with patch("careerbench_runner.evals.tasks.start_eval_run") as task:
            with self.assertLogs("careerbench_runner.evals.receivers", level="WARNING"):
                JobStatusReconciler().reconcile(tx)
        self.assertFalse(EvalRun.objects.filter(synthetic_job=job).exists())
        task.delay.assert_not_called()
