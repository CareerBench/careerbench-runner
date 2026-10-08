"""Eval knobs on POST /api/generate-synthetic-data are stored and used by auto-eval."""
from __future__ import annotations

import json
import uuid
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from rest_framework_api_key.models import APIKey

from careerbench_runner.content.models import EvalDefinition, GoalDefinition, Persona
from careerbench_runner.jobs.enums import JobStatus, TranscriptStatus
from careerbench_runner.jobs.models import EvalRun, SyntheticJob, Transcript
from careerbench_runner.jobs.services import JobStatusReconciler
from careerbench_runner.targets.models import Target

_PANEL = [{"provider": "anthropic", "model_identifier": "claude-default"}]
_MIXED = [
    {"provider": "anthropic", "model_identifier": "claude-sonnet-4-6"},
    {"provider": "openai", "model_identifier": "gpt-4.1"},
]


class JobEvalSpecTests(TestCase):
    def setUp(self) -> None:
        _, key = APIKey.objects.create_key(name="tests")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")
        Persona.objects.create(user_persona="A learner.", slug="learner")
        GoalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="explore",
            name="Explore",
            body="Explore.",
            external_refs={"external_id": str(uuid.uuid4())},
            content_hash="h",
        )
        self.eval_def = EvalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="scope",
            name="Scope",
            description="d",
            judge_body="in scope?",
            content_hash="hash",
        )

    def _submit(self, **extra):
        with patch("careerbench_runner.jobs.tasks.run_transcript"):
            return self.client.post(
                "/api/generate-synthetic-data",
                data=json.dumps({"job_name": "j", "persona_ids": [], "goal_ids": [], **extra}),
                content_type="application/json",
            )

    def test_judges_and_effort_are_stored_on_the_job(self) -> None:
        resp = self._submit(
            judges=[{"provider": "anthropic", "model_identifier": "claude-opus-4-6", "effort": "low"}],
            judge_mode="batch",
            eval_ids=[str(self.eval_def.content_id)],
            applicability_model="claude-haiku-4-5",
            applicability_provider="anthropic",
        )
        self.assertEqual(resp.status_code, 202, resp.content)
        body = resp.json()
        job = SyntheticJob.objects.get()
        self.assertEqual(body["auto_evaluate"], True)
        self.assertEqual(body["eval_spec"], job.eval_spec)
        self.assertEqual(
            job.eval_spec,
            {
                "judges": [
                    {"provider": "anthropic", "model_identifier": "claude-opus-4-6", "effort": "low"}
                ],
                "eval_ids": [str(self.eval_def.content_id)],
                "applicability_model": "claude-haiku-4-5",
                "applicability_provider": "anthropic",
                "judge_mode": "batch",
            },
        )

    def test_openai_judge_rejects_effort(self) -> None:
        resp = self._submit(
            judges=[{"provider": "openai", "model_identifier": "gpt-4.1", "effort": "high"}]
        )
        self.assertEqual(resp.status_code, 422)

    def test_openai_is_accepted_only_as_an_additional_judge(self) -> None:
        resp = self._submit(judges=_MIXED)
        self.assertEqual(resp.status_code, 202, resp.content)
        self.assertEqual(SyntheticJob.objects.get().eval_spec, {"judges": _MIXED})

        resp = self._submit(judges=[{"provider": "openai", "model_identifier": "gpt-4.1"}])
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("anthropic judge", resp.json()["detail"])
        for extra in (
            {"applicability_provider": "openai"},
            {"persona_llm": {"provider": "openai", "model_identifier": "gpt-4.1"}},
        ):
            with self.subTest(extra=extra):
                self.assertEqual(self._submit(**extra).status_code, 422)
        self.assertEqual(SyntheticJob.objects.count(), 1)

    def test_unknown_eval_ids_are_rejected(self) -> None:
        resp = self._submit(eval_ids=[str(uuid.uuid4())])
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_omitting_eval_knobs_stores_nothing(self) -> None:
        resp = self._submit()
        self.assertEqual(resp.status_code, 202, resp.content)
        self.assertIsNone(resp.json()["eval_spec"])
        self.assertIsNone(SyntheticJob.objects.get().eval_spec)

    def test_empty_judges_list_stores_nothing_like_empty_eval_ids(self) -> None:
        resp = self._submit(judges=[], eval_ids=[])
        self.assertEqual(resp.status_code, 202, resp.content)
        self.assertIsNone(SyntheticJob.objects.get().eval_spec)

    def test_retrieve_echoes_eval_spec(self) -> None:
        spec = {
            "judges": [{"provider": "anthropic", "model_identifier": "claude-opus-4-6", "effort": "low"}]
        }
        job = SyntheticJob.objects.create(
            name="j",
            target=Target.objects.create(name="t", interface="echo", url="https://x.test"),
            eval_spec=spec,
            auto_evaluate=False,
        )
        resp = self.client.get("/api/retrieve-synthetic-data", {"synthetic_job_id": str(job.uuid)})
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual(body["eval_spec"], spec)
        self.assertEqual(body["auto_evaluate"], False)


@override_settings(JUDGE_PANEL=_PANEL)
class AutoEvalUsesJobSpecTests(TestCase):
    def setUp(self) -> None:
        self.target = Target.objects.create(name="t", interface="echo", url="https://x.test")
        self.persona = Persona.objects.create(user_persona="p", slug="p")
        self.eval_def = EvalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="scope",
            name="Scope",
            description="d",
            judge_body="in scope?",
            content_hash="hash",
        )

    def test_auto_eval_uses_the_job_panel_not_the_deployment_default(self) -> None:
        job = SyntheticJob.objects.create(
            name="j",
            target=self.target,
            eval_spec={
                "judges": [
                    {"provider": "anthropic", "model_identifier": "claude-opus-4-6", "effort": "high"}
                ]
            },
        )
        tx = Transcript.objects.create(
            parent_job=job, persona=self.persona, status=TranscriptStatus.COMPLETED
        )
        with patch("careerbench_runner.evals.tasks.start_eval_run"):
            JobStatusReconciler().reconcile(tx)
        run = EvalRun.objects.get(synthetic_job=job)
        self.assertEqual(
            run.judges,
            [{"provider": "anthropic", "model_identifier": "claude-opus-4-6", "effort": "high"}],
        )

    def test_evaluate_job_falls_back_to_the_job_snapshot(self) -> None:
        _, key = APIKey.objects.create_key(name="evals")
        client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")
        job = SyntheticJob.objects.create(
            name="j",
            target=self.target,
            status=JobStatus.COMPLETED,
            auto_evaluate=False,
            eval_spec={"judges": _MIXED},
        )
        Transcript.objects.create(
            parent_job=job, persona=self.persona, status=TranscriptStatus.COMPLETED
        )
        with patch("careerbench_runner.evals.tasks.start_eval_run"):
            resp = client.post(
                "/api/evaluate-job",
                data=json.dumps({"eval_run_name": "manual", "synthetic_job_id": str(job.uuid)}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 202, resp.content)
        self.assertEqual(EvalRun.objects.get().judges, _MIXED)

    def _manual_job(self, eval_spec: dict) -> SyntheticJob:
        job = SyntheticJob.objects.create(
            name="j",
            target=self.target,
            status=JobStatus.COMPLETED,
            auto_evaluate=False,
            eval_spec=eval_spec,
        )
        Transcript.objects.create(
            parent_job=job, persona=self.persona, status=TranscriptStatus.COMPLETED
        )
        return job

    def _evaluate(self, job: SyntheticJob, **extra):
        _, key = APIKey.objects.create_key(name=f"evals-{uuid.uuid4()}")
        client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")
        with patch("careerbench_runner.evals.tasks.start_eval_run"):
            return client.post(
                "/api/evaluate-job",
                data=json.dumps(
                    {"eval_run_name": "manual", "synthetic_job_id": str(job.uuid), **extra}
                ),
                content_type="application/json",
            )

    def test_fields_sent_on_evaluate_job_win_over_the_snapshot(self) -> None:
        job = self._manual_job(
            {
                "judges": [
                    {"provider": "anthropic", "model_identifier": "claude-opus-4-6", "effort": "high"}
                ],
                "judge_mode": "batch",
            }
        )
        resp = self._evaluate(job, judges=_MIXED, judge_mode="sync")
        self.assertEqual(resp.status_code, 202, resp.content)
        run = EvalRun.objects.get()
        self.assertEqual(run.judges, _MIXED)
        self.assertEqual(run.judge_mode, "sync")

    def test_evaluate_job_rejects_openai_outside_the_additional_judge_slot(self) -> None:
        job = self._manual_job({})
        resp = self._evaluate(job, judges=[{"provider": "openai", "model_identifier": "gpt-4.1"}])
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("anthropic judge", resp.json()["detail"])
        resp = self._evaluate(job, applicability_provider="openai")
        self.assertEqual(resp.status_code, 422, resp.content)
        self.assertFalse(EvalRun.objects.exists())

    def test_judge_mode_and_applicability_fall_back_to_the_snapshot(self) -> None:
        job = self._manual_job(
            {
                "judge_mode": "batch",
                "applicability_model": "claude-haiku-4-5",
                "applicability_provider": "anthropic",
            }
        )
        resp = self._evaluate(job)
        self.assertEqual(resp.status_code, 202, resp.content)
        run = EvalRun.objects.get()
        self.assertEqual(run.judge_mode, "batch")
        self.assertEqual(run.applicability_model, "anthropic/claude-haiku-4-5")
