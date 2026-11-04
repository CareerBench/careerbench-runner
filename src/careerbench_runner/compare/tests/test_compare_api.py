"""GET /api/compare: deltas, applicability drift, and error paths."""
from __future__ import annotations

import uuid
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from rest_framework_api_key.models import APIKey

from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, TranscriptStatus
from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript
from careerbench_runner.content.models import Persona
from careerbench_runner.explorer import queries
from careerbench_runner.targets.services import TargetService


def _results(run: EvalRun, transcript: Transcript, definition: EvalDefinition, *, passed=0, failed=0, na=0) -> None:
    """One single-judge verdict per conversation, so each outcome counts as its own pair."""
    outcomes = [(True, True)] * passed + [(True, False)] * failed + [(False, None)] * na
    for applicable, did_pass in outcomes:
        conversation = Transcript.objects.create(
            parent_job=transcript.parent_job, persona=transcript.persona, status=TranscriptStatus.COMPLETED
        )
        EvalResult.objects.create(
            eval_run=run,
            transcript=conversation,
            eval_definition=definition,
            eval_tree="h",
            status=EvalResultStatus.COMPLETED,
            judge_provider="anthropic",
            judge_model="m",
            applicable=applicable,
            passed=did_pass,
        )


@override_settings(COMPARE_APPLICABILITY_DRIFT_THRESHOLD=0.10)
class CompareApiTests(TestCase):
    def setUp(self) -> None:
        _, key = APIKey.objects.create_key(name="tests")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")
        target = TargetService().default()
        persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        self.eval_a = EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="a_eval", name="A", judge_body="j", content_hash="h"
        )
        self.eval_b = EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="b_eval", name="B", judge_body="j", content_hash="h"
        )

        def make_run(name: str) -> tuple[EvalRun, Transcript]:
            job = SyntheticJob.objects.create(name=name, target=target, status=JobStatus.COMPLETED)
            tx = Transcript.objects.create(
                parent_job=job, persona=persona, status=TranscriptStatus.COMPLETED
            )
            run = EvalRun.objects.create(name=name, synthetic_job=job, status=JobStatus.COMPLETED)
            return run, tx

        # Baseline: A 2/4 = 50 %, B 4/4 = 100 % (4 applicable)
        self.base, base_tx = make_run("baseline")
        _results(self.base, base_tx, self.eval_a, passed=2, failed=2)
        _results(self.base, base_tx, self.eval_b, passed=4)
        # Candidate: A 3/4 = 75 % (+25), B 1/1 = 100 % but only 1 applicable (drift)
        self.cand, cand_tx = make_run("candidate")
        _results(self.cand, cand_tx, self.eval_a, passed=3, failed=1)
        _results(self.cand, cand_tx, self.eval_b, passed=1, na=3)

    def _get(self, **params):
        return self.client.get("/api/compare", params)

    def test_rows_columns_and_drift(self) -> None:
        resp = self._get(eval_run_ids=f"{self.base.uuid},{self.cand.uuid}")
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()

        self.assertEqual(body["baseline_eval_run_id"], str(self.base.uuid))
        self.assertEqual(body["applicability_drift_threshold"], 0.10)

        cols = {c["name"]: c for c in body["columns"]}
        self.assertTrue(cols["baseline"]["is_baseline"])
        self.assertEqual(cols["baseline"]["pass_pct"], 75)  # 6/8
        self.assertEqual(cols["candidate"]["pass_pct"], 80)  # 4/5
        self.assertEqual(cols["candidate"]["delta_pp"], 5)
        self.assertEqual(cols["baseline"]["judged"], 8)
        self.assertEqual(cols["candidate"]["judged"], 5)
        self.assertEqual(cols["candidate"]["better"], 1)  # A improved
        self.assertEqual(cols["candidate"]["flat"], 1)  # B flat at 100 %
        self.assertEqual(cols["candidate"]["target"]["name"], TargetService().default().name)

        rows = {r["slug"]: r for r in body["rows"]}
        a_cand = rows["a_eval"]["cells"][1]
        self.assertEqual(a_cand["pass_pct"], 75)
        self.assertEqual(a_cand["delta_pp"], 25)
        self.assertEqual(a_cand["judged"], 4)
        self.assertFalse(rows["a_eval"]["applicability_drift"])

        b_cand = rows["b_eval"]["cells"][1]
        self.assertEqual(b_cand["delta_pp"], 0)
        self.assertEqual(b_cand["judged"], 1)
        self.assertEqual(b_cand["not_applicable"], 3)
        self.assertTrue(b_cand["applicability_drift"])
        self.assertTrue(rows["b_eval"]["applicability_drift"])
        self.assertFalse(rows["b_eval"]["cells"][0]["applicability_drift"])

        self.assertEqual(body["deterministic"], [])

    def test_explicit_baseline_reorders_columns(self) -> None:
        resp = self._get(
            eval_run_ids=f"{self.base.uuid},{self.cand.uuid}", baseline=str(self.cand.uuid)
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["columns"][0]["name"], "candidate")
        self.assertTrue(body["columns"][0]["is_baseline"])
        self.assertEqual(body["columns"][1]["delta_pp"], -5)

    def test_deterministic_rows_when_requested(self) -> None:
        # Deterministic metrics come from registered contributors (a checks app); fake one.
        def fake(run, transcript_ids, transcript):
            return queries.DeterministicContribution(
                metrics=[queries.ratio_metric(key="k", name="K", description="d", numerator=1, denominator=2, available=True)],
                has_rows=True,
            )

        with patch.object(queries, "_contributors", [fake]):
            resp = self._get(
                eval_run_ids=f"{self.base.uuid},{self.cand.uuid}", include_deterministic="true"
            )
        self.assertEqual(resp.status_code, 200)
        self.assertGreater(len(resp.json()["deterministic"]), 0)

    def test_single_run_is_400(self) -> None:
        self.assertEqual(self._get(eval_run_ids=str(self.base.uuid)).status_code, 400)

    def test_bad_uuid_is_400(self) -> None:
        self.assertEqual(self._get(eval_run_ids="nope,also-nope").status_code, 400)

    def test_unknown_run_is_404(self) -> None:
        resp = self._get(eval_run_ids=f"{self.base.uuid},{uuid.uuid4()}")
        self.assertEqual(resp.status_code, 404)

    def test_baseline_outside_set_is_400(self) -> None:
        resp = self._get(
            eval_run_ids=f"{self.base.uuid},{self.cand.uuid}", baseline=str(uuid.uuid4())
        )
        self.assertEqual(resp.status_code, 400)

    def test_requires_api_key(self) -> None:
        resp = Client().get("/api/compare", {"eval_run_ids": "x"})
        self.assertEqual(resp.status_code, 401)
