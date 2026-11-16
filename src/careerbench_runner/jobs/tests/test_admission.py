"""Per-queue admission gate tests."""
from __future__ import annotations

import uuid
from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone

from careerbench_runner.jobs import queues
from careerbench_runner.jobs.admission import AdmissionGate
from careerbench_runner.jobs.enums import EvalResultStatus, JudgeMode, TranscriptStatus
from careerbench_runner.jobs.admission import ConcurrencyLimitReached
from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript
from careerbench_runner.content.models import Persona
from careerbench_runner.targets.interfaces.echo.interface import EchoInterface
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.registry import registry


class SlowEcho(EchoInterface):
    key = "slow"
    queue = "gen.slow"
    is_default = False


class GateFixtureMixin:
    def setUp(self) -> None:
        super().setUp()
        self.persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        registry.register(SlowEcho)
        self.addCleanup(registry.unregister, "slow")
        self.http_target = Target.objects.create(name="fast", interface="echo", url="https://fast.test")
        self.mcp_target = Target.objects.create(name="slow", interface="slow", url="http://slow.test/")

    def _transcripts(self, target: Target, n: int, status=TranscriptStatus.PENDING) -> SyntheticJob:
        job = SyntheticJob.objects.create(name=f"job-{target.name}", target=target)
        for _ in range(n):
            Transcript.objects.create(
                parent_job=job, persona=self.persona, status=status
            )
        return job

    def _eval_results(self, job: SyntheticJob, n: int) -> None:
        run = EvalRun.objects.create(name="run", synthetic_job=job)
        definition = EvalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="e",
            name="E",
            judge_body="judge",
            content_hash="h",
        )
        transcript = job.transcripts.first()
        for _ in range(n):
            EvalResult.objects.create(
                eval_run=run,
                transcript=transcript,
                eval_definition=definition,
                eval_tree="h",
                status=EvalResultStatus.PENDING,
            )


@override_settings(
    MAX_CONCURRENT_GEN=2, MAX_CONCURRENT_GEN_SLOW=1, MAX_CONCURRENT_EVAL=3
)
class ConcurrencyGateTests(GateFixtureMixin, TestCase):
    def test_counts_are_per_queue(self) -> None:
        job = self._transcripts(self.http_target, 2)
        self._transcripts(self.mcp_target, 1)
        self._eval_results(job, 2)
        gate = AdmissionGate()
        self.assertEqual(gate.current_active_count(queues.GEN), 2)
        self.assertEqual(gate.current_active_count("gen.slow"), 1)
        self.assertEqual(gate.current_active_count(queues.EVAL), 2)

    def test_saturated_queue_raises_with_queue_name(self) -> None:
        self._transcripts(self.http_target, 2)
        gate = AdmissionGate()
        with self.assertRaises(ConcurrencyLimitReached) as ctx:
            gate.check(queues.GEN)
        self.assertEqual(ctx.exception.queue, queues.GEN)
        self.assertEqual(ctx.exception.max_concurrent_tasks, 2)

    def test_other_queues_stay_open(self) -> None:
        self._transcripts(self.http_target, 2)
        gate = AdmissionGate()
        gate.check("gen.slow")
        gate.check(queues.EVAL)

    def test_terminal_rows_do_not_count(self) -> None:
        self._transcripts(self.http_target, 5, status=TranscriptStatus.COMPLETED)
        AdmissionGate().check(queues.GEN)

    def test_rows_left_in_progress_by_a_gone_task_do_not_hold_the_queue(self) -> None:
        stale = timezone.now() - timedelta(hours=3)  # past hard kill + redelivery window
        stuck = self._transcripts(self.http_target, 2, status=TranscriptStatus.IN_PROGRESS)
        stuck.transcripts.update(updated_at=stale)
        live = self._transcripts(self.http_target, 1, status=TranscriptStatus.IN_PROGRESS)
        queued = self._transcripts(self.http_target, 1)
        queued.transcripts.update(updated_at=timezone.now() - timedelta(days=3))  # waiting its turn
        gate = AdmissionGate()
        self.assertEqual(gate.current_active_count(queues.GEN), 2)

        self._eval_results(live, 2)
        rows = EvalResult.objects.all()
        rows.update(status=EvalResultStatus.IN_PROGRESS, updated_at=stale)
        EvalRun.objects.update(judge_mode=JudgeMode.SYNC)
        self.assertEqual(gate.current_active_count(queues.EVAL), 0)
        EvalRun.objects.update(judge_mode=JudgeMode.BATCH)  # beat's poll owns them, not the sweeper
        rows.update(judge_provider="openrouter", judge_model="vendor/model")  # Celery tasks, never swept
        self.assertEqual(gate.current_active_count(queues.EVAL), 2)

    def test_rows_waiting_on_a_provider_batch_do_not_hold_the_queue(self) -> None:
        job = self._transcripts(self.http_target, 1)
        self._eval_results(job, 10)
        EvalRun.objects.update(judge_mode=JudgeMode.BATCH)
        rows = EvalResult.objects.all()
        gate = AdmissionGate()
        self.assertEqual(gate.current_active_count(queues.EVAL), 0)  # stubs the submission task pages through
        rows.update(status=EvalResultStatus.IN_PROGRESS)  # applicability checks out in a batch
        self.assertEqual(gate.current_active_count(queues.EVAL), 0)
        rows.update(judge_provider="anthropic", judge_model="claude")  # judge requests out in a batch
        self.assertEqual(gate.current_active_count(queues.EVAL), 0)
        gate.check(queues.EVAL)

    def test_batch_run_judges_on_a_provider_without_a_batch_api_still_count(self) -> None:
        job = self._transcripts(self.http_target, 1)
        self._eval_results(job, 4)
        EvalRun.objects.update(judge_mode=JudgeMode.BATCH)
        rows = list(EvalResult.objects.order_by("pk"))
        EvalResult.objects.filter(pk__in=[r.pk for r in rows[:3]]).update(
            status=EvalResultStatus.IN_PROGRESS, judge_provider="openrouter", judge_model="vendor/model"
        )  # evals.run_judge_row tasks
        EvalResult.objects.filter(pk=rows[3].pk).update(
            status=EvalResultStatus.IN_PROGRESS, judge_provider="openai", judge_model="gpt"
        )
        with self.assertRaises(ConcurrencyLimitReached) as ctx:
            AdmissionGate().check(queues.EVAL)
        self.assertEqual(ctx.exception.active_tasks, 3)

    def test_sync_rows_count_next_to_a_batch_run(self) -> None:
        job = self._transcripts(self.http_target, 1)
        self._eval_results(job, 50)
        EvalRun.objects.update(judge_mode=JudgeMode.BATCH)
        EvalResult.objects.update(status=EvalResultStatus.IN_PROGRESS, judge_provider="anthropic", judge_model="claude")
        self._eval_results(job, 3)  # a sync run (the model default)
        self.assertEqual(AdmissionGate().current_active_count(queues.EVAL), 3)

    def test_unknown_queue_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            AdmissionGate().check("nope")


class QueueSettingsTests(TestCase):
    def test_task_routes_use_known_queue_names(self) -> None:
        from django.conf import settings

        routed = {r["queue"] for r in settings.CELERY_TASK_ROUTES.values()}
        self.assertTrue(routed <= set(queues.known_queues()), routed)
        self.assertEqual(settings.CELERY_TASK_DEFAULT_QUEUE, queues.DEFAULT)

    def test_per_queue_caps_default_to_global(self) -> None:
        # The dev .env sets only MAX_CONCURRENT_CELERY_TASKS, so the per-queue
        # values inherited it.
        from django.conf import settings

        for name in ("MAX_CONCURRENT_GEN", "MAX_CONCURRENT_EVAL"):
            self.assertEqual(getattr(settings, name), settings.MAX_CONCURRENT_CELERY_TASKS, name)
