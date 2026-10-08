"""Celery delivery guarantees for eval tasks."""
import uuid
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from careerbench_runner.content.models import EvalDefinition, Persona
from careerbench_runner.evals.services import materialize_judge_rows
from careerbench_runner.evals.tasks import run_eval_pair, start_eval_run
from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, TranscriptStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript
from careerbench_runner.targets.models import Target


class EvalTaskOptionsTests(SimpleTestCase):
    def test_run_pair_is_redelivered_when_its_worker_dies(self) -> None:
        # Judge runs are the memory-heavy step; an OOM-killed worker must not
        # strand the pair as pending (seen on a 512 MB eval worker).
        self.assertTrue(run_eval_pair.acks_late)
        self.assertTrue(run_eval_pair.reject_on_worker_lost)

    def test_start_eval_run_is_redelivered_when_its_worker_dies(self) -> None:
        # Full-bench start materialises the applicability payload; an OOM-killed
        # worker must not leave the run in_progress with no batches.
        self.assertTrue(start_eval_run.acks_late)
        self.assertTrue(start_eval_run.reject_on_worker_lost)


class RedeliveredPairTests(TestCase):
    def test_a_finished_pair_is_not_judged_again(self) -> None:
        target = Target.objects.create(name="t", interface="echo", url="https://x.test")
        persona = Persona.objects.create(user_persona="p", slug="p")
        job = SyntheticJob.objects.create(name="j", target=target)
        tx = Transcript.objects.create(parent_job=job, persona=persona, status=TranscriptStatus.COMPLETED)
        definition = EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="e", name="E", judge_body="j", content_hash="h"
        )
        run = EvalRun.objects.create(name="r", synthetic_job=job, judges=[{"provider": "anthropic", "model_identifier": "m"}])
        result = EvalResult.objects.create(
            eval_run=run,
            transcript=tx,
            eval_definition=definition,
            eval_tree="h",
            status=EvalResultStatus.COMPLETED,
            judge_provider="anthropic",
            judge_model="m",
        )
        with patch("careerbench_runner.evals.tasks.EvalPairExecutor") as executor:
            run_eval_pair(str(result.uuid))
        executor.assert_not_called()

    def test_materialise_reuses_panel_rows(self) -> None:
        target = Target.objects.create(name="t2", interface="echo", url="https://x.test")
        persona = Persona.objects.create(user_persona="p2", slug="p2")
        job = SyntheticJob.objects.create(name="j2", target=target)
        tx = Transcript.objects.create(parent_job=job, persona=persona, status=TranscriptStatus.COMPLETED)
        definition = EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="e2", name="E2", judge_body="j", content_hash="h"
        )
        judges = [
            {"provider": "anthropic", "model_identifier": "a"},
            {"provider": "openai", "model_identifier": "b"},
        ]
        run = EvalRun.objects.create(name="r2", synthetic_job=job, judges=judges)
        stub = EvalResult.objects.create(
            eval_run=run,
            transcript=tx,
            eval_definition=definition,
            eval_tree="h",
            status=EvalResultStatus.PENDING,
        )
        materialize_judge_rows(stub, judges, "applies")
        materialize_judge_rows(stub, judges, "applies")
        self.assertEqual(
            EvalResult.objects.filter(eval_run=run, transcript=tx, eval_definition=definition).count(),
            2,
        )
