"""GET /api/synthetic-jobs and GET /api/transcripts/{uuid}."""
from __future__ import annotations

import uuid

from django.test import Client, TestCase
from rest_framework_api_key.models import APIKey

from careerbench_runner.jobs.enums import JobStatus, TranscriptStatus
from careerbench_runner.jobs.models import Message, SyntheticJob, Transcript
from careerbench_runner.content.models import Persona
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.services import TargetService


class ReadApiTests(TestCase):
    def setUp(self) -> None:
        _, key = APIKey.objects.create_key(name="tests")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")
        self.persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        self.default_target = TargetService().default()
        self.other_target = Target.objects.create(
            name="other", interface="echo", url="https://other.test"
        )
        self.job_a = SyntheticJob.objects.create(
            name="a", target=self.default_target, status=JobStatus.COMPLETED
        )
        self.job_b = SyntheticJob.objects.create(
            name="b", target=self.other_target, status=JobStatus.PENDING
        )
        self.tx = Transcript.objects.create(
            parent_job=self.job_a,
            persona=self.persona,
            status=TranscriptStatus.COMPLETED,
            message_count=2,
        )
        Transcript.objects.create(
            parent_job=self.job_a, persona=self.persona, status=TranscriptStatus.FAILED
        )
        Transcript.objects.create(parent_job=self.job_b, persona=self.persona)
        Message.objects.create(transcript=self.tx, type="learner", text_content="Hi", sequence_number=0)
        Message.objects.create(transcript=self.tx, type="advisor", text_content="Hello", sequence_number=1)

    def test_list_jobs_newest_first_with_totals(self) -> None:
        resp = self.client.get("/api/synthetic-jobs")
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual(body["total"], 2)
        self.assertEqual([j["job_name"] for j in body["items"]], ["b", "a"])
        a = body["items"][1]
        self.assertEqual(a["totals"]["transcripts_total"], 2)
        self.assertEqual(a["totals"]["transcripts_completed"], 1)
        self.assertEqual(a["totals"]["transcripts_failed"], 1)
        self.assertEqual(a["target"]["target_id"], str(self.default_target.uuid))

    def test_list_jobs_filters(self) -> None:
        resp = self.client.get("/api/synthetic-jobs", {"target_id": str(self.other_target.uuid)})
        self.assertEqual([j["job_name"] for j in resp.json()["items"]], ["b"])
        resp = self.client.get("/api/synthetic-jobs", {"status": "completed"})
        self.assertEqual([j["job_name"] for j in resp.json()["items"]], ["a"])
        resp = self.client.get("/api/synthetic-jobs", {"page": 2, "page_size": 1})
        self.assertEqual(resp.json()["items"][0]["job_name"], "a")

    def test_retrieve_clamps_page_bounds(self) -> None:
        resp = self.client.get(
            "/api/retrieve-synthetic-data",
            {"synthetic_job_id": str(self.job_a.uuid), "page": -3, "page_size": 0},
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual((body["transcripts"]["page"], body["transcripts"]["page_size"]), (1, 1))
        huge = self.client.get(
            "/api/retrieve-synthetic-data",
            {"synthetic_job_id": str(self.job_a.uuid), "page_size": 10000},
        )
        self.assertEqual(huge.json()["transcripts"]["page_size"], 200)

    def test_transcript_detail_with_messages(self) -> None:
        resp = self.client.get(f"/api/transcripts/{self.tx.uuid}")
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual(body["synthetic_job_id"], str(self.job_a.uuid))
        self.assertEqual([m["type"] for m in body["messages"]], ["learner", "advisor"])
        self.assertEqual(body["metrics"]["message_count"], 2)

    def test_cost_is_not_exposed(self) -> None:
        """Cost is admin-only: the API returns token counts but no cost."""
        Transcript.objects.filter(pk=self.tx.pk).update(
            total_cost=1.23,
            persona_total_cost=0.45,
            persona_prompt_tokens=100,
            persona_completion_tokens=20,
        )
        tx = self.client.get(f"/api/transcripts/{self.tx.uuid}").json()
        self.assertNotIn("total_cost", tx["metrics"])
        self.assertNotIn("persona_total_cost", tx["metrics"])
        self.assertEqual(tx["metrics"]["persona_prompt_tokens"], 100)
        self.assertEqual(tx["metrics"]["persona_completion_tokens"], 20)
        job = self.client.get(
            "/api/retrieve-synthetic-data", {"synthetic_job_id": str(self.job_a.uuid)}
        ).json()
        self.assertNotIn("total_cost", job["metrics"])
        self.assertNotIn("persona_total_cost", job["metrics"])
        self.assertEqual(job["metrics"]["persona_prompt_tokens"], 100)
        self.assertNotIn("total_cost", job["transcripts"]["items"][0]["metrics"] or {})
        self.assertNotIn("persona_total_cost", job["transcripts"]["items"][0]["metrics"] or {})

    def test_transcript_detail_without_messages(self) -> None:
        resp = self.client.get(f"/api/transcripts/{self.tx.uuid}", {"include_messages": "false"})
        self.assertIsNone(resp.json()["messages"])

    def test_unknown_transcript_is_404(self) -> None:
        self.assertEqual(self.client.get(f"/api/transcripts/{uuid.uuid4()}").status_code, 404)

    def test_requires_api_key(self) -> None:
        self.assertEqual(Client().get("/api/synthetic-jobs").status_code, 401)
