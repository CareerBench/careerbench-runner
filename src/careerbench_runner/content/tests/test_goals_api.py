"""GET /api/goals."""
from __future__ import annotations

import uuid

from django.test import Client, TestCase
from rest_framework_api_key.models import APIKey

from unittest.mock import patch

from careerbench_runner.content.models import GoalDefinition, Persona


class GoalsApiTests(TestCase):
    def setUp(self) -> None:
        _, key = APIKey.objects.create_key(name="tests")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")
        self.published = GoalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="explore",
            name="Explore",
            description="Find a direction",
            body="Explore.",
            external_refs={"external_id": str(uuid.uuid4())},
            content_hash="h1",
        )
        GoalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="draft",
            name="Draft",
            status="proposed",
            body="Draft.",
            external_refs={"external_id": str(uuid.uuid4())},
            content_hash="h2",
        )

    def test_lists_only_published_goals(self) -> None:
        resp = self.client.get("/api/goals")
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual([g["slug"] for g in body], ["explore"])
        self.assertEqual(body[0]["goal_id"], str(self.published.content_id))
        self.assertEqual(body[0]["external_refs"], self.published.external_refs)
        self.assertEqual(body[0]["description"], "Find a direction")

    def test_requires_api_key(self) -> None:
        self.assertEqual(Client().get("/api/goals").status_code, 401)


class PersonaListTests(TestCase):
    def setUp(self) -> None:
        _, key = APIKey.objects.create_key(name="personas")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")
        Persona.objects.create(user_persona="A learner.", slug="learner")

    def test_lists_a_requested_count(self) -> None:
        resp = self.client.get("/api/user-persona", {"number_of_personas": 1})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(len(resp.json()), 1)

    def test_a_negative_count_is_rejected(self) -> None:
        resp = self.client.get("/api/user-persona", {"number_of_personas": -1})
        self.assertEqual(resp.status_code, 422, resp.content)


class UnmappedGoalTests(TestCase):
    """Goals without external refs load; an interface that needs none runs them."""

    def setUp(self) -> None:
        _, key = APIKey.objects.create_key(name="tests")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")
        Persona.objects.create(user_persona="p", slug="p")
        self.goal = GoalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="unmapped", name="Unmapped", body="Body.",
            external_refs={}, content_hash="h",
        )

    def _submit(self, target_id: str | None):
        import json

        payload = {"job_name": "j", "persona_ids": [], "goal_ids": [str(self.goal.content_id)]}
        if target_id:
            payload["target_id"] = target_id
        with patch("careerbench_runner.jobs.tasks.run_transcript"):
            return self.client.post(
                "/api/generate-synthetic-data", data=json.dumps(payload), content_type="application/json"
            )

    def test_listed_with_empty_refs(self) -> None:
        body = self.client.get("/api/goals").json()
        self.assertEqual(body[0]["external_refs"], {})

    def test_an_interface_without_goal_requirements_accepts_unmapped_goals(self) -> None:
        resp = self._submit(None)  # the default echo target validates nothing
        self.assertEqual(resp.status_code, 202, resp.content)
