"""The stuck-work sweeper fails only rows no live task can still own."""
from __future__ import annotations

import uuid
from datetime import timedelta

from celery.schedules import crontab
from django.conf import settings
from django.test import TestCase
from django.utils import timezone

from careerbench_runner.content.models import EvalDefinition, Persona
from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, JudgeMode, TranscriptStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript
from careerbench_runner.jobs.sweeper import StuckWorkSweeper
from careerbench_runner.targets.models import Target

STALE = timedelta(hours=3)  # past the 30 min hard kill + 1 h redelivery window
FRESH = timedelta(minutes=10)


def age(row, by: timedelta) -> None:
    type(row).objects.filter(pk=row.pk).update(updated_at=timezone.now() - by)


class SweeperTests(TestCase):
    def setUp(self) -> None:
        target = Target.objects.create(name="t", interface="echo", url="https://x.test")
        self.persona = Persona.objects.create(user_persona="p", slug="p")
        self.job = SyntheticJob.objects.create(name="j", target=target, status=JobStatus.IN_PROGRESS)
        self.eval = EvalDefinition.objects.create(content_id=uuid.uuid4(), slug="e", name="E", judge_body="J", content_hash="h")

    def transcript(self, status: str, by: timedelta) -> Transcript:
        tx = Transcript.objects.create(parent_job=self.job, persona=self.persona, status=status)
        age(tx, by)
        return tx

    def row(self, run: EvalRun, status: str, by: timedelta) -> EvalResult:
        tx = Transcript.objects.create(parent_job=self.job, persona=self.persona, status=TranscriptStatus.COMPLETED)
        row = EvalResult.objects.create(eval_run=run, transcript=tx, eval_definition=self.eval, eval_tree="t", status=status)
        age(row, by)
        return row

    def test_stale_in_progress_transcripts_fail_and_settle_their_job(self) -> None:
        stuck = self.transcript(TranscriptStatus.IN_PROGRESS, STALE)
        self.transcript(TranscriptStatus.COMPLETED, STALE)
        self.assertEqual(StuckWorkSweeper().sweep(), (1, 0))
        stuck.refresh_from_db()
        self.assertEqual((stuck.status, stuck.completion_reason), (TranscriptStatus.FAILED, "stuck"))
        self.assertIsNotNone(stuck.completed_at)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, JobStatus.PARTIAL)

    def test_live_and_queued_transcripts_are_left_alone(self) -> None:
        live = self.transcript(TranscriptStatus.IN_PROGRESS, FRESH)
        queued = self.transcript(TranscriptStatus.PENDING, timedelta(days=3))
        self.assertEqual(StuckWorkSweeper().sweep(), (0, 0))
        for tx in (live, queued):
            before = tx.status
            tx.refresh_from_db()
            self.assertEqual(tx.status, before)

    def test_stale_sync_eval_rows_fail_and_settle_their_run(self) -> None:
        run = EvalRun.objects.create(name="r", synthetic_job=self.job, judges=[], judge_mode=JudgeMode.SYNC, status=JobStatus.IN_PROGRESS)
        stuck = self.row(run, EvalResultStatus.IN_PROGRESS, STALE)
        live = self.row(run, EvalResultStatus.IN_PROGRESS, FRESH)
        self.assertEqual(StuckWorkSweeper().sweep(), (0, 1))
        stuck.refresh_from_db()
        live.refresh_from_db()
        self.assertEqual((stuck.status, stuck.error, stuck.passed), (EvalResultStatus.FAILED, True, None))
        self.assertEqual(live.status, EvalResultStatus.IN_PROGRESS)
        run.refresh_from_db()
        self.assertEqual(run.status, JobStatus.IN_PROGRESS)  # the live row keeps it open

    def test_batch_mode_rows_belong_to_the_batch_poller(self) -> None:
        run = EvalRun.objects.create(name="r", synthetic_job=self.job, judges=[], judge_mode=JudgeMode.BATCH, status=JobStatus.IN_PROGRESS)
        row = self.row(run, EvalResultStatus.IN_PROGRESS, timedelta(days=1))
        self.assertEqual(StuckWorkSweeper().sweep(), (0, 0))
        row.refresh_from_db()
        self.assertEqual(row.status, EvalResultStatus.IN_PROGRESS)

    def test_beat_runs_it_every_other_day_on_a_crontab(self) -> None:
        entry = settings.CELERY_BEAT_SCHEDULE["jobs-sweep-stuck"]
        self.assertEqual(entry["task"], "jobs.sweep_stuck")
        self.assertIsInstance(entry["schedule"], crontab)
