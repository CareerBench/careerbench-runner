"""GET /api/eval-runs."""
from __future__ import annotations

import uuid

from django.test import Client, TestCase
from rest_framework_api_key.models import APIKey

from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, TranscriptStatus
from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript
from careerbench_runner.content.models import Persona
from careerbench_runner.targets.services import TargetService


class EvalRunListTests(TestCase):
    def setUp(self) -> None:
        _, key = APIKey.objects.create_key(name="tests")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")
        persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        target = TargetService().default()
        self.job = SyntheticJob.objects.create(name="job", target=target, status=JobStatus.COMPLETED)
        other_job = SyntheticJob.objects.create(name="other", target=target)
        definition = EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="e", name="E", judge_body="j", content_hash="h"
        )
        self.run = EvalRun.objects.create(
            name="run-1",
            synthetic_job=self.job,
            status=JobStatus.COMPLETED,
            judges=[{"provider": "anthropic", "model_identifier": "m"}],
            applicability_model="anthropic/m",
        )
        EvalRun.objects.create(name="run-2", synthetic_job=other_job, status=JobStatus.PENDING)
        # Totals count conversation × eval pairs, so each outcome gets its own conversation.
        outcomes = [
            dict(applicable=True, passed=True, status=EvalResultStatus.COMPLETED),
            dict(applicable=True, passed=False, status=EvalResultStatus.COMPLETED),
            dict(applicable=False, passed=None, status=EvalResultStatus.COMPLETED),
            dict(applicable=True, passed=None, error=True, status=EvalResultStatus.FAILED),
        ]
        for outcome in outcomes:
            tx = Transcript.objects.create(parent_job=self.job, persona=persona, status=TranscriptStatus.COMPLETED)
            EvalResult.objects.create(
                eval_run=self.run, transcript=tx, eval_definition=definition, eval_tree="h", **outcome
            )

    def test_list_with_totals(self) -> None:
        resp = self.client.get("/api/eval-runs")
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual(body["total"], 2)
        self.assertEqual([r["eval_run_name"] for r in body["items"]], ["run-2", "run-1"])
        run1 = body["items"][1]
        self.assertEqual(run1["totals"]["tasks_total"], 4)
        self.assertEqual(run1["totals"]["passed"], 1)
        self.assertEqual(run1["totals"]["failed"], 1)
        self.assertEqual(run1["totals"]["not_applicable"], 1)
        self.assertEqual(run1["totals"]["errors"], 1)
        self.assertEqual(run1["judges"], [{"provider": "anthropic", "model_identifier": "m"}])

    def test_filters(self) -> None:
        resp = self.client.get("/api/eval-runs", {"synthetic_job_id": str(self.job.uuid)})
        self.assertEqual([r["eval_run_name"] for r in resp.json()["items"]], ["run-1"])
        resp = self.client.get("/api/eval-runs", {"status": "pending"})
        self.assertEqual([r["eval_run_name"] for r in resp.json()["items"]], ["run-2"])

    def test_retrieve_totals_match_list_totals(self) -> None:
        listed = self.client.get("/api/eval-runs", {"synthetic_job_id": str(self.job.uuid)}).json()["items"][0]
        single = self.client.get("/api/retrieve-eval-run", {"eval_run_id": str(self.run.uuid)}).json()
        self.assertEqual(listed["totals"], single["totals"])

    def test_requires_api_key(self) -> None:
        self.assertEqual(Client().get("/api/eval-runs").status_code, 401)
