"""The reconcilers emit signals; a failing receiver never breaks them."""
from __future__ import annotations

import uuid

from django.test import TestCase

from careerbench_runner.content.models import EvalDefinition, Persona
from careerbench_runner.evals.services import EvalRunReconciler, _emit_eval_run_terminal
from careerbench_runner.evals.signals import eval_run_terminal
from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, TranscriptStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript
from careerbench_runner.jobs.services import JobStatusReconciler
from careerbench_runner.jobs.signals import job_terminal
from careerbench_runner.targets.models import Target


class TerminalSignalTests(TestCase):
    def setUp(self) -> None:
        self.target = Target.objects.create(name="t", interface="echo", url="https://x.test")
        self.persona = Persona.objects.create(user_persona="p", slug="p")

    def test_job_terminal_fires_once_the_job_settles_and_survives_a_bad_receiver(self) -> None:
        seen = []

        def good(sender, *, job, **kw):
            seen.append(job.uuid)

        def bad(sender, *, job, **kw):
            raise RuntimeError("receiver exploded")

        job_terminal.connect(good, dispatch_uid="test-good")
        job_terminal.connect(bad, dispatch_uid="test-bad")
        try:
            job = SyntheticJob.objects.create(name="j", target=self.target)
            tx = Transcript.objects.create(parent_job=job, persona=self.persona, status=TranscriptStatus.COMPLETED)
            with self.assertLogs("careerbench_runner.jobs.services", level="ERROR") as logs:
                JobStatusReconciler().reconcile(tx)
        finally:
            job_terminal.disconnect(dispatch_uid="test-good")
            job_terminal.disconnect(dispatch_uid="test-bad")
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.COMPLETED)
        self.assertEqual(seen, [job.uuid])
        self.assertIn("receiver exploded", "\n".join(logs.output))
        JobStatusReconciler().reconcile(tx)
        self.assertEqual(seen, [job.uuid])

    def test_eval_run_terminal_carries_the_run(self) -> None:
        seen = []

        def good(sender, *, run, **kw):
            seen.append(run.uuid)

        eval_run_terminal.connect(good, dispatch_uid="test-run")
        try:
            job = SyntheticJob.objects.create(name="j", target=self.target)
            run = EvalRun.objects.create(name="r", synthetic_job=job, status=JobStatus.COMPLETED, judges=[])
            _emit_eval_run_terminal(run)
        finally:
            eval_run_terminal.disconnect(dispatch_uid="test-run")
        self.assertEqual(seen, [run.uuid])

    def test_eval_run_terminal_fires_once_when_reconcile_runs_twice(self) -> None:
        seen = []

        def good(sender, *, run, **kw):
            seen.append(run.uuid)

        eval_run_terminal.connect(good, dispatch_uid="test-run-once")
        try:
            job = SyntheticJob.objects.create(name="j", target=self.target)
            tx = Transcript.objects.create(parent_job=job, persona=self.persona, status=TranscriptStatus.COMPLETED)
            definition = EvalDefinition.objects.create(
                content_id=uuid.uuid4(), slug="e", name="E", judge_body="j", content_hash="h"
            )
            run = EvalRun.objects.create(name="r", synthetic_job=job, status=JobStatus.IN_PROGRESS, judges=[])
            EvalResult.objects.create(
                eval_run=run,
                transcript=tx,
                eval_definition=definition,
                eval_tree="h",
                applicable=True,
                passed=True,
                status=EvalResultStatus.COMPLETED,
            )
            EvalRunReconciler().reconcile_run(run)
            EvalRunReconciler().reconcile_run(run)
        finally:
            eval_run_terminal.disconnect(dispatch_uid="test-run-once")
        run.refresh_from_db()
        self.assertEqual(run.status, JobStatus.COMPLETED)
        self.assertEqual(seen, [run.uuid])
