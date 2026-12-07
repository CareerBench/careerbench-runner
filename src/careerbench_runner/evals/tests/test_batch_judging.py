"""Batch-mode eval runs, driven with a fake batch client that ends batches on demand."""
from __future__ import annotations

import json
import uuid
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from rest_framework_api_key.models import APIKey

from careerbench_runner.content.models import EvalDefinition, Persona
from careerbench_runner.evals.batching import JudgeBatchService, custom_id
from careerbench_runner.evals.schemas import ApplicabilityVerdict
from careerbench_runner.evals.signals import eval_run_terminal
from careerbench_runner.evals.tasks import start_eval_run
from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, JudgeBatchStage, JudgeBatchStatus, JudgeMode, TranscriptStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun, JudgeBatch, SyntheticJob, Transcript
from careerbench_runner.llm.batch import BaseBatchClient, BatchOutcome, BatchStatus
from careerbench_runner.llm.pricing import MODEL_PRICING
from careerbench_runner.targets.models import Target

PANEL = [{"provider": "anthropic", "model_identifier": "claude-sonnet-4-6"}]
MIXED_PANEL = PANEL + [{"provider": "openai", "model_identifier": "gpt-4.1"}]


class FakeBatchClient(BaseBatchClient):
    """Records submissions; a test ends a batch by handing it the outcomes."""

    provider = "anthropic"

    def __init__(self) -> None:
        self.submitted: dict[str, list] = {}
        self.ended: dict[str, list[BatchOutcome]] = {}
        self.canceled: list[str] = []

    def submit(self, requests):
        batch_id = f"msgbatch_{len(self.submitted) + 1}"
        self.submitted[batch_id] = list(requests)
        return batch_id

    def status(self, batch_id):
        return BatchStatus("ended" if batch_id in self.ended else "in_progress")

    def results(self, batch_id):
        yield from self.ended[batch_id]

    def cancel(self, batch_id):
        self.canceled.append(batch_id)

    # helpers
    def end(self, batch_id: str, outcomes: list[BatchOutcome]) -> None:
        self.ended[batch_id] = outcomes

    def latest(self) -> str:
        return f"msgbatch_{len(self.submitted)}"

    def ids(self, batch_id: str) -> list[str]:
        return [r.custom_id for r in self.submitted[batch_id]]


def ok(custom: str, data: dict, in_tokens: int = 1000, out_tokens: int = 100) -> BatchOutcome:
    return BatchOutcome(custom, "succeeded", data=data, usage={"input_tokens": in_tokens, "output_tokens": out_tokens, "cache_read_input_tokens": 0})


class BatchFixtureMixin:
    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeBatchClient()
        patcher = patch("careerbench_runner.evals.batching.batch_client_for", side_effect=lambda p: self.fake if p == "anthropic" else None)
        patcher.start()
        self.addCleanup(patcher.stop)
        # A priced model so the batch usage turns into a cost (the table is a deployment concern).
        pricing = patch.dict(MODEL_PRICING, {"claude-sonnet-4-6": {"provider": "anthropic", "input_usd_per_mtok": 3.0, "cached_input_usd_per_mtok": 0.3, "output_usd_per_mtok": 15.0}})
        pricing.start()
        self.addCleanup(pricing.stop)
        target = Target.objects.create(name="t", interface="echo", url="https://x.test")
        self.job = SyntheticJob.objects.create(name="j", target=target, status=JobStatus.COMPLETED)
        persona = Persona.objects.create(user_persona="p", slug="p")
        self.tx = Transcript.objects.create(parent_job=self.job, persona=persona, status=TranscriptStatus.COMPLETED)
        self.gated = EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="gated", name="Gated", judge_body="Judge {{transcript}}",
            applicability_body="Does it apply? {{transcript}}", content_hash="h",
        )
        self.open = EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="open", name="Open", judge_body="Judge {{transcript}}", content_hash="h",
        )
        self.terminal: list = []
        eval_run_terminal.connect(self._on_terminal, dispatch_uid="batch-tests")
        self.addCleanup(eval_run_terminal.disconnect, dispatch_uid="batch-tests")

    def _on_terminal(self, sender, *, run, **kw):
        self.terminal.append(run.uuid)

    def make_run(self, judges=PANEL, judge_mode=JudgeMode.BATCH, evals=None) -> EvalRun:
        run = EvalRun.objects.create(
            name="r", synthetic_job=self.job, judges=judges, judge_mode=judge_mode,
            applicability_model="anthropic/claude-sonnet-4-6",
        )
        evals = evals or [self.gated, self.open]
        start_eval_run(str(run.uuid), [str(self.tx.uuid)], [str(e.content_id) for e in evals])
        run.refresh_from_db()
        return run

    def poll(self) -> int:
        return JudgeBatchService().poll()


class TwoStageTests(BatchFixtureMixin, TestCase):
    def test_gate_then_judge_then_settle(self) -> None:
        run = self.make_run()
        self.assertEqual(run.status, JobStatus.IN_PROGRESS)
        # Stage 1: only the gated pair is in the applicability batch; the open one is applicable already.
        (batch,) = JudgeBatch.objects.filter(eval_run=run)
        self.assertEqual((batch.stage, batch.status, batch.requests_total, batch.attempt), (JudgeBatchStage.APPLICABILITY, JudgeBatchStatus.OPEN, 1, 1))
        gated_row = EvalResult.objects.get(eval_run=run, eval_definition=self.gated)
        open_row = EvalResult.objects.get(eval_run=run, eval_definition=self.open)
        self.assertEqual(self.fake.ids(batch.provider_batch_id), [custom_id(JudgeBatchStage.APPLICABILITY, gated_row)])
        self.assertEqual(open_row.applicability_reasoning, "No applicability gate; always applies.")
        self.assertEqual(self.poll(), 0)  # still processing

        self.fake.end(batch.provider_batch_id, [ok(custom_id(JudgeBatchStage.APPLICABILITY, gated_row), {"applicable": True, "reasoning": "It applies."}, in_tokens=500, out_tokens=50)])
        self.assertEqual(self.poll(), 1)
        batch.refresh_from_db()
        self.assertEqual((batch.status, batch.requests_succeeded), (JudgeBatchStatus.ENDED, 1))
        # Stage 2: one judge request per applicable pair, one batch for the anthropic judge.
        judge_batch = JudgeBatch.objects.get(eval_run=run, stage=JudgeBatchStage.JUDGE)
        self.assertEqual(judge_batch.requests_total, 2)
        gated_row.refresh_from_db()
        self.assertEqual((gated_row.applicable, gated_row.applicability_reasoning, gated_row.judge_provider), (True, "It applies.", "anthropic"))
        self.assertEqual(gated_row.applicability_prompt_tokens, 500)  # the gate's usage lands on the stub
        self.assertEqual(gated_row.judge_prompt_tokens, 0)
        self.assertEqual(self.terminal, [])

        self.fake.end(judge_batch.provider_batch_id, [
            ok(custom_id(JudgeBatchStage.JUDGE, gated_row), {"passed": True, "reasoning": "Good."}, in_tokens=2000, out_tokens=200),
            ok(custom_id(JudgeBatchStage.JUDGE, open_row), {"passed": False, "reasoning": "Bad."}),
        ])
        self.poll()
        run.refresh_from_db()
        self.assertEqual(run.status, JobStatus.COMPLETED)
        self.assertEqual(self.terminal, [run.uuid])
        gated_row.refresh_from_db(); open_row.refresh_from_db()
        self.assertEqual((gated_row.passed, gated_row.reasoning, gated_row.status), (True, "Good.", EvalResultStatus.COMPLETED))
        self.assertEqual((open_row.passed, open_row.reasoning), (False, "Bad."))
        self.assertEqual(gated_row.applicability_prompt_tokens, 500)
        self.assertEqual(gated_row.applicability_completion_tokens, 50)
        self.assertEqual(gated_row.judge_prompt_tokens, 2000)
        self.assertEqual(gated_row.judge_completion_tokens, 200)
        # Gate 500 in + 50 out, judge 2000 in + 200 out, at sonnet $3/$15 per MTok, batch half price.
        self.assertAlmostEqual(gated_row.total_cost, 0.005625, places=6)

    def test_the_byte_limit_splits_batches_in_both_stages(self) -> None:
        with patch("careerbench_runner.evals.batching.MAX_BYTES_PER_BATCH", 1):
            gated2 = EvalDefinition.objects.create(
                content_id=uuid.uuid4(), slug="gated2", name="Gated 2", judge_body="Judge {{transcript}}",
                applicability_body="Does it apply? {{transcript}}", content_hash="h",
            )
            run = self.make_run(evals=[self.gated, gated2])
            app_batches = JudgeBatch.objects.filter(eval_run=run, stage=JudgeBatchStage.APPLICABILITY)
            self.assertEqual([b.requests_total for b in app_batches], [1, 1])
            for batch in app_batches:
                self.fake.end(batch.provider_batch_id, [ok(c, {"applicable": True, "reasoning": "yes"}) for c in self.fake.ids(batch.provider_batch_id)])
            self.poll()
        judge_batches = JudgeBatch.objects.filter(eval_run=run, stage=JudgeBatchStage.JUDGE)
        self.assertEqual([b.requests_total for b in judge_batches], [1, 1])

    def test_request_sizes_are_computed_once_per_request_not_per_append(self) -> None:
        from careerbench_runner.llm.batch import BatchRequest

        evals = [
            EvalDefinition.objects.create(
                content_id=uuid.uuid4(), slug=f"g{i}", name=f"G{i}", judge_body="Judge {{transcript}}",
                applicability_body="Does it apply? {{transcript}}", content_hash="h",
            )
            for i in range(6)
        ]
        calls = []
        real_size = BatchRequest.size

        def counting_size(request):
            calls.append(request.custom_id)
            return real_size.fget(request)

        with patch.object(BatchRequest, "size", property(counting_size)):
            self.make_run(evals=evals)
        # One read on append plus at most two in chunk_requests at submission, however
        # many requests follow; re-summing the pending list on every append read the
        # first request once per later append.
        self.assertEqual(len(set(calls)), len(evals))
        self.assertLessEqual(max(calls.count(c) for c in calls), 3)

    def test_not_applicable_pairs_skip_the_judge_stage(self) -> None:
        run = self.make_run(evals=[self.gated])
        (batch,) = JudgeBatch.objects.filter(eval_run=run)
        row = EvalResult.objects.get(eval_run=run)
        self.fake.end(batch.provider_batch_id, [ok(custom_id(JudgeBatchStage.APPLICABILITY, row), {"applicable": False, "reasoning": "Off topic."})])
        self.poll()
        row.refresh_from_db(); run.refresh_from_db()
        self.assertEqual((row.applicable, row.status, row.passed, row.judge_provider), (False, EvalResultStatus.COMPLETED, None, ""))
        self.assertFalse(JudgeBatch.objects.filter(eval_run=run, stage=JudgeBatchStage.JUDGE).exists())
        self.assertEqual(run.status, JobStatus.COMPLETED)
        self.assertEqual(self.terminal, [run.uuid])

    def test_a_provider_without_a_batch_api_is_judged_as_tasks(self) -> None:
        with patch("careerbench_runner.evals.tasks.run_judge_row") as task:
            run = self.make_run(judges=MIXED_PANEL, evals=[self.open])
        judge_batch = JudgeBatch.objects.get(eval_run=run, stage=JudgeBatchStage.JUDGE)
        self.assertEqual((judge_batch.provider, judge_batch.requests_total), ("anthropic", 1))
        openai_row = EvalResult.objects.get(eval_run=run, judge_provider="openai")
        task.delay.assert_called_once_with(str(openai_row.uuid))
        self.assertEqual(openai_row.status, EvalResultStatus.IN_PROGRESS)


class FailureTests(BatchFixtureMixin, TestCase):
    def test_invalid_requests_are_error_rows_and_server_failures_are_resubmitted_once(self) -> None:
        run = self.make_run(evals=[self.open])
        rows = list(EvalResult.objects.filter(eval_run=run))
        (row,) = rows
        batch = JudgeBatch.objects.get(eval_run=run)
        # Expired on the first attempt: resubmitted as attempt 2, the run stays open.
        self.fake.end(batch.provider_batch_id, [BatchOutcome(custom_id(JudgeBatchStage.JUDGE, row), "expired", error="expired", retryable=True)])
        self.poll()
        retry = JudgeBatch.objects.get(eval_run=run, attempt=2)
        self.assertEqual((retry.status, retry.requests_total, retry.stage), (JudgeBatchStatus.OPEN, 1, JudgeBatchStage.JUDGE))
        batch.refresh_from_db()
        self.assertEqual(batch.requests_expired, 1)
        run.refresh_from_db()
        self.assertEqual(run.status, JobStatus.IN_PROGRESS)
        # Expired again: recorded as an error row, no third attempt.
        self.fake.end(retry.provider_batch_id, [BatchOutcome(custom_id(JudgeBatchStage.JUDGE, row), "expired", error="expired", retryable=True)])
        self.poll()
        row.refresh_from_db(); run.refresh_from_db()
        self.assertTrue(row.error)
        self.assertIn("expired", row.reasoning)
        self.assertEqual(JudgeBatch.objects.filter(eval_run=run).count(), 2)
        self.assertEqual(run.status, JobStatus.FAILED)  # every applicable row errored
        self.assertEqual(self.terminal, [run.uuid])

    def test_an_invalid_request_and_a_bad_verdict_are_error_rows_without_retry(self) -> None:
        run = self.make_run(judges=PANEL, evals=[self.open, self.gated])
        gated_row = EvalResult.objects.get(eval_run=run, eval_definition=self.gated)
        open_row = EvalResult.objects.get(eval_run=run, eval_definition=self.open)
        app_batch = JudgeBatch.objects.get(eval_run=run, stage=JudgeBatchStage.APPLICABILITY)
        self.fake.end(app_batch.provider_batch_id, [ok(custom_id(JudgeBatchStage.APPLICABILITY, gated_row), {"applicable": True, "reasoning": "yes"})])
        self.poll()
        judge_batch = JudgeBatch.objects.get(eval_run=run, stage=JudgeBatchStage.JUDGE)
        self.fake.end(judge_batch.provider_batch_id, [
            BatchOutcome(custom_id(JudgeBatchStage.JUDGE, gated_row), "errored", error="invalid_request_error: too long", retryable=False),
            ok(custom_id(JudgeBatchStage.JUDGE, open_row), {"passed": "maybe", "reasoning": ""}),
        ])
        self.poll()
        gated_row.refresh_from_db(); open_row.refresh_from_db(); run.refresh_from_db()
        self.assertTrue(gated_row.error)
        self.assertIn("invalid_request_error", gated_row.reasoning)
        self.assertTrue(open_row.error)
        self.assertIn("failed validation", open_row.reasoning)
        self.assertEqual(JudgeBatch.objects.filter(eval_run=run).count(), 2)  # no retry batch
        self.assertEqual(run.status, JobStatus.FAILED)

    def test_a_failed_applicability_request_gates_in_as_an_error_row(self) -> None:
        run = self.make_run(evals=[self.gated])
        row = EvalResult.objects.get(eval_run=run)
        batch = JudgeBatch.objects.get(eval_run=run)
        self.fake.end(batch.provider_batch_id, [BatchOutcome(custom_id(JudgeBatchStage.APPLICABILITY, row), "errored", error="invalid_request_error: x", retryable=False)])
        self.poll()
        row.refresh_from_db(); run.refresh_from_db()
        self.assertEqual((row.applicable, row.error, row.reasoning, row.judge_provider), (True, True, "Applicability gate failed", "anthropic"))
        self.assertEqual(run.status, JobStatus.FAILED)


class SubmitAndIngestRaceTests(BatchFixtureMixin, TestCase):
    def test_a_failed_submission_leaves_its_rows_closed_as_errors(self) -> None:
        with patch.object(self.fake, "submit", side_effect=RuntimeError("503")):
            run = self.make_run(evals=[self.gated])
        row = EvalResult.objects.get(eval_run=run)
        self.assertEqual((row.status, row.error), (EvalResultStatus.COMPLETED, True))
        self.assertEqual(run.status, JobStatus.FAILED)

    def test_a_batch_is_ingested_once_even_from_a_stale_poll(self) -> None:
        run = self.make_run(evals=[self.gated])
        stale = JudgeBatch.objects.get(eval_run=run)
        row = EvalResult.objects.get(eval_run=run)
        self.fake.end(stale.provider_batch_id, [ok(custom_id(JudgeBatchStage.APPLICABILITY, row), {"applicable": False, "reasoning": "no"}, in_tokens=500)])
        service = JudgeBatchService()
        self.assertTrue(service.ingest(stale, self.fake))
        self.assertFalse(service.ingest(stale, self.fake))  # the object still says open
        row.refresh_from_db()
        self.assertEqual(row.applicability_prompt_tokens, 500)
        self.assertEqual(self.terminal, [run.uuid])


class SlicedSubmitTests(BatchFixtureMixin, TestCase):
    """A submit past its deadline stops and is continued, never resubmitting a row."""

    def setUp(self) -> None:
        super().setUp()
        persona = Persona.objects.get(slug="p")
        self.txs = [self.tx] + [
            Transcript.objects.create(parent_job=self.job, persona=persona, status=TranscriptStatus.COMPLETED) for _ in range(2)
        ]
        # Every check sees the deadline passed; one stub per page so stage 1 has three pages.
        expired = patch("careerbench_runner.evals.batching.submit_deadline", return_value=0.0)
        expired.start()
        self.addCleanup(expired.stop)
        pages = JudgeBatchService._stub_pages
        paged = patch.object(JudgeBatchService, "_stub_pages", lambda svc, run, stubs: pages(svc, run, stubs, page_size=1))
        paged.start()
        self.addCleanup(paged.stop)

    def start(self, evals) -> tuple[EvalRun, object]:
        run = EvalRun.objects.create(
            name="r", synthetic_job=self.job, judges=PANEL, judge_mode=JudgeMode.BATCH,
            applicability_model="anthropic/claude-sonnet-4-6",
        )
        with patch("careerbench_runner.evals.tasks.start_eval_run.delay") as delay:
            start_eval_run(str(run.uuid), [str(t.uuid) for t in self.txs], [str(e.content_id) for e in evals])
        return run, delay

    def submitted(self, stage: str) -> list[str]:
        return [c for b in JudgeBatch.objects.filter(stage=stage) for c in self.fake.ids(b.provider_batch_id)]

    def test_stage_one_continues_in_new_tasks_and_judging_waits_for_it(self) -> None:
        run, delay = self.start([self.gated])
        delay.assert_called_once_with(str(run.uuid), [], [])
        run.refresh_from_db()
        self.assertEqual(run.status, JobStatus.IN_PROGRESS)
        self.assertEqual(EvalResult.objects.filter(eval_run=run, status=EvalResultStatus.PENDING).count(), 2)

        # The first chunk comes back before the rest is submitted: no judging yet.
        first = JudgeBatch.objects.get(eval_run=run)
        (cid,) = self.fake.ids(first.provider_batch_id)
        self.fake.end(first.provider_batch_id, [ok(cid, {"applicable": True, "reasoning": "yes"})])
        self.poll()
        self.assertFalse(JudgeBatch.objects.filter(eval_run=run, stage=JudgeBatchStage.JUDGE).exists())

        with patch("careerbench_runner.evals.tasks.start_eval_run.delay") as delay:
            start_eval_run(str(run.uuid), [], [])
            delay.assert_called_once_with(str(run.uuid), [], [])
            start_eval_run(str(run.uuid), [], [])
            delay.assert_called_once()  # the last slice does not re-enqueue
        app_ids = self.submitted(JudgeBatchStage.APPLICABILITY)
        self.assertEqual(sorted(app_ids), sorted(custom_id(JudgeBatchStage.APPLICABILITY, r) for r in EvalResult.objects.filter(eval_run=run)))
        self.assertFalse(EvalResult.objects.filter(eval_run=run, status=EvalResultStatus.PENDING).exists())

        # Stage 2 starts once stage 1 is fully submitted and its batches have ended.
        for batch in JudgeBatch.objects.filter(eval_run=run, status=JudgeBatchStatus.OPEN):
            self.fake.end(batch.provider_batch_id, [ok(c, {"applicable": True, "reasoning": "yes"}) for c in self.fake.ids(batch.provider_batch_id)])
        self.poll()
        self.assertTrue(JudgeBatch.objects.filter(eval_run=run, stage=JudgeBatchStage.JUDGE).exists())

    def test_judge_stage_stops_at_its_deadline_and_the_next_ingest_continues(self) -> None:
        with patch("careerbench_runner.evals.batching.MAX_REQUESTS_PER_BATCH", 1):
            run, delay = self.start([self.open])
            while delay.called:  # stage 1 has nothing to gate but still pages in slices
                with patch("careerbench_runner.evals.tasks.start_eval_run.delay") as delay:
                    start_eval_run(str(run.uuid), [], [])
            for expected in (1, 2, 3):
                self.assertEqual(JudgeBatch.objects.filter(eval_run=run, stage=JudgeBatchStage.JUDGE).count(), expected)
                (open_batch,) = JudgeBatch.objects.filter(eval_run=run, status=JudgeBatchStatus.OPEN)
                self.fake.end(open_batch.provider_batch_id, [ok(c, {"passed": True, "reasoning": "ok"}) for c in self.fake.ids(open_batch.provider_batch_id)])
                self.poll()
        judge_ids = self.submitted(JudgeBatchStage.JUDGE)
        self.assertEqual(len(judge_ids), 3)
        self.assertEqual(len(set(judge_ids)), 3)
        run.refresh_from_db()
        self.assertEqual(run.status, JobStatus.COMPLETED)
        self.assertEqual(self.terminal, [run.uuid])

    def test_a_crash_after_batches_are_out_leaves_the_run_resumable(self) -> None:
        run, _ = self.start([self.gated])
        with patch("careerbench_runner.evals.batching.format_transcript", side_effect=RuntimeError("boom")):
            start_eval_run(str(run.uuid), [], [])
        run.refresh_from_db()
        self.assertEqual((run.status, run.completed_at), (JobStatus.IN_PROGRESS, None))
        self.assertEqual(EvalResult.objects.filter(eval_run=run, status=EvalResultStatus.PENDING).count(), 2)


@override_settings(JUDGE_MODE="sync")
class ApiTests(BatchFixtureMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        _, key = APIKey.objects.create_key(name="tests")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")

    def post(self, path, payload=None):
        return self.client.post(path, data=json.dumps(payload or {}), content_type="application/json")

    def test_judge_mode_defaults_from_settings_and_can_be_batch(self) -> None:
        with patch("careerbench_runner.evals.tasks.start_eval_run.delay"):
            sync = self.post("/api/evaluate-job", {"eval_run_name": "s", "synthetic_job_id": str(self.job.uuid), "judges": PANEL})
            self.assertEqual(sync.status_code, 202, sync.content)
            self.assertEqual(sync.json()["judge_mode"], "sync")
            batch = self.post("/api/evaluate-job", {"eval_run_name": "b", "synthetic_job_id": str(self.job.uuid), "judges": PANEL, "judge_mode": "batch"})
            self.assertEqual(batch.status_code, 202, batch.content)
            self.assertEqual(batch.json()["judge_mode"], "batch")
            self.assertEqual(EvalRun.objects.get(uuid=batch.json()["eval_run_id"]).judge_mode, JudgeMode.BATCH)
        bad = self.post("/api/evaluate-job", {"eval_run_name": "x", "synthetic_job_id": str(self.job.uuid), "judge_mode": "later"})
        self.assertEqual(bad.status_code, 422)

    def test_retrieve_lists_the_batches_and_cancel_stops_the_run(self) -> None:
        run = self.make_run(evals=[self.gated, self.open])
        got = self.client.get(f"/api/retrieve-eval-run?eval_run_id={run.uuid}").json()
        self.assertEqual(got["judge_mode"], "batch")
        (b,) = got["batches"]
        self.assertEqual((b["stage"], b["status"], b["requests_total"], b["provider_batch_id"]), ("applicability", "open", 1, "msgbatch_1"))

        resp = self.post(f"/api/eval-runs/{run.uuid}/cancel")
        self.assertEqual(resp.status_code, 202, resp.content)
        body = resp.json()
        self.assertEqual((body["batches_canceled"], body["results_canceled"]), (1, 2))
        self.assertEqual(self.fake.canceled, ["msgbatch_1"])
        run.refresh_from_db()
        self.assertEqual(run.status, JobStatus.FAILED)
        self.assertEqual(JudgeBatch.objects.get(eval_run=run).status, JudgeBatchStatus.CANCELED)
        self.assertTrue(all(r.status == EvalResultStatus.FAILED and r.reasoning == "Canceled" for r in EvalResult.objects.filter(eval_run=run)))
        self.assertEqual(self.terminal, [run.uuid])
        self.assertEqual(self.post(f"/api/eval-runs/{run.uuid}/cancel").status_code, 409)
        self.assertEqual(self.post(f"/api/eval-runs/{uuid.uuid4()}/cancel").status_code, 404)

    @override_settings(EVAL_DISPATCH_SEQUENTIAL=False)
    def test_sync_runs_dispatch_pairs_as_before(self) -> None:
        with patch("careerbench_runner.evals.tasks.run_eval_pair") as pair:
            run = self.make_run(judge_mode=JudgeMode.SYNC, evals=[self.open])
        self.assertEqual(pair.delay.call_count, 1)
        self.assertFalse(JudgeBatch.objects.filter(eval_run=run).exists())
        self.assertEqual(EvalResult.objects.get(eval_run=run).status, EvalResultStatus.PENDING)


class PromptCacheOrderTests(BatchFixtureMixin, TestCase):
    """Pairs sharing a rubric stay next to each other, and batch requests mark the rubric cacheable."""

    def setUp(self) -> None:
        super().setUp()
        persona = Persona.objects.create(user_persona="p2", slug="p2")
        self.tx2 = Transcript.objects.create(parent_job=self.job, persona=persona, status=TranscriptStatus.COMPLETED)
        self.gated2 = EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="gated2", name="Gated 2", judge_body="Second judge {{transcript}}",
            applicability_body="Does the second apply? {{transcript}}", content_hash="h",
        )

    def start(self, judge_mode=JudgeMode.BATCH) -> EvalRun:
        run = EvalRun.objects.create(
            name="r", synthetic_job=self.job, judges=PANEL, judge_mode=judge_mode,
            applicability_model="anthropic/claude-sonnet-4-6",
        )
        transcripts = [str(self.tx.uuid), str(self.tx2.uuid)]
        start_eval_run(str(run.uuid), transcripts, [str(self.gated.content_id), str(self.gated2.content_id)])
        return run

    @override_settings(EVAL_DISPATCH_SEQUENTIAL=False)
    def test_stubs_are_eval_major(self) -> None:
        with patch("careerbench_runner.evals.tasks.run_eval_pair") as pair:
            run = self.start(judge_mode=JudgeMode.SYNC)
        rows = list(EvalResult.objects.filter(eval_run=run).order_by("pk"))
        self.assertEqual([r.eval_definition_id for r in rows], [rows[0].eval_definition_id] * 2 + [rows[2].eval_definition_id] * 2)
        dispatched = [c.args[0] for c in pair.delay.call_args_list]
        self.assertEqual(dispatched, [str(r.uuid) for r in rows])

    def test_batch_requests_are_grouped_by_eval_and_mark_the_rubric(self) -> None:
        run = self.start()
        (batch,) = JudgeBatch.objects.filter(eval_run=run)
        requests = self.fake.submitted[batch.provider_batch_id]
        prompts = [r.prompt for r in requests]
        self.assertTrue(prompts[0].startswith("Does it apply?") and prompts[1].startswith("Does it apply?"))
        self.assertTrue(prompts[2].startswith("Does the second apply?") and prompts[3].startswith("Does the second apply?"))
        self.assertEqual([r.cacheable_prefix_chars for r in requests], [len("Does it apply? ")] * 2 + [len("Does the second apply? ")] * 2)

        self.fake.end(batch.provider_batch_id, [ok(c, {"applicable": True, "reasoning": "yes"}) for c in self.fake.ids(batch.provider_batch_id)])
        self.poll()
        judge_batch = JudgeBatch.objects.get(eval_run=run, stage=JudgeBatchStage.JUDGE)
        judge_prompts = [r.prompt for r in self.fake.submitted[judge_batch.provider_batch_id]]
        self.assertEqual([p.split(" ")[0] for p in judge_prompts], ["Judge", "Judge", "Second", "Second"])

    @override_settings(JUDGE_PROMPT_CACHE=False)
    def test_the_kill_switch_sends_no_cacheable_prefix(self) -> None:
        run = self.start()
        (batch,) = JudgeBatch.objects.filter(eval_run=run)
        self.assertEqual({r.cacheable_prefix_chars for r in self.fake.submitted[batch.provider_batch_id]}, {0})

    def test_ingest_logs_the_cache_hit_rate_per_batch_and_eval(self) -> None:
        run = self.start()
        (batch,) = JudgeBatch.objects.filter(eval_run=run)
        outcomes = [
            BatchOutcome(c, "succeeded", data={"applicable": False, "reasoning": "no"},
                         usage={"input_tokens": 100, "cache_read_input_tokens": 300, "cache_write_1h_tokens": 0})
            for c in self.fake.ids(batch.provider_batch_id)
        ]
        self.fake.end(batch.provider_batch_id, outcomes)
        with self.assertLogs("careerbench_runner.evals.batching", level="INFO") as logs:
            self.poll()
        cache_lines = [line for line in logs.output if "Prompt cache" in line]
        self.assertEqual(len(cache_lines), 3)  # the batch, then each of its two evals
        self.assertIn("1200 read, 0 written, 400 uncached prompt tokens (75% read from cache)", cache_lines[0])
        self.assertTrue(any("eval gated2" in line for line in cache_lines))

    def test_ingest_records_cache_writes_on_the_row(self) -> None:
        run = self.start()
        (batch,) = JudgeBatch.objects.filter(eval_run=run)
        outcomes = [
            BatchOutcome(c, "succeeded", data={"applicable": False, "reasoning": "no"},
                         usage={"input_tokens": 100, "cache_write_1h_tokens": 3000})
            for c in self.fake.ids(batch.provider_batch_id)
        ]
        self.fake.end(batch.provider_batch_id, outcomes)
        self.poll()
        for row in EvalResult.objects.filter(eval_run=run):
            self.assertEqual(row.applicability_prompt_tokens, 3100)
            self.assertEqual(row.cache_write_tokens, {"applicability": {"5m": 0, "1h": 3000}})
