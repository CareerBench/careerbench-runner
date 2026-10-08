"""Per-job persona LLM override on submission."""
from __future__ import annotations

import json
import uuid
from unittest.mock import patch

import httpx
from django.test import Client, TestCase, override_settings
from rest_framework_api_key.models import APIKey

from careerbench_runner.content.models import GoalDefinition, Persona
from careerbench_runner.conversation.prompts import PROMPT_RULESET_VERSION
from careerbench_runner.jobs.models import SyntheticJob


class PersonaLLMOverrideTests(TestCase):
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

    def _submit(self, **extra) -> int:
        with patch("careerbench_runner.jobs.tasks.run_transcript"):
            resp = self.client.post(
                "/api/generate-synthetic-data",
                data=json.dumps({"job_name": "j", "persona_ids": [], "goal_ids": [], **extra}),
                content_type="application/json",
            )
        return resp.status_code

    @override_settings(ANTHROPIC_THINKING_TYPE="adaptive", ANTHROPIC_THINKING_EFFORT="high")
    def test_the_override_is_stored_on_the_job_with_the_ruleset_stamp(self) -> None:
        status = self._submit(
            persona_llm={"provider": "Anthropic", "model_identifier": "claude-sonnet-5"}
        )
        self.assertEqual(status, 202)
        self.assertEqual(
            SyntheticJob.objects.get().persona_llm,
            {
                "provider": "anthropic",
                "model_identifier": "claude-sonnet-5",
                "temperature": 0.7,
                "effort": "high",
                "prompt_ruleset": PROMPT_RULESET_VERSION,
            },
        )

    @override_settings(PERSONA_ROLEPLAYING_LLM="model-from-settings")
    def test_omitting_the_override_keeps_the_settings_snapshot(self) -> None:
        status = self._submit()
        self.assertEqual(status, 202)
        job = SyntheticJob.objects.get()
        self.assertEqual(job.persona_llm["model_identifier"], "model-from-settings")

    @override_settings(OPENROUTER_API_KEY="or-test", OPENROUTER_BASE_URL="https://openrouter.test/api/v1")
    def test_an_openrouter_persona_is_checked_against_the_model_list(self) -> None:
        models = httpx.Response(
            200,
            json={"data": [{"id": "anthropic/claude-sonnet-4.6"}]},
            request=httpx.Request("GET", "https://openrouter.test/api/v1/models"),
        )
        with patch("careerbench_runner.llm.openrouter_client.httpx.get", return_value=models):
            self.assertEqual(self._submit(persona_llm={"provider": "openrouter", "model_identifier": "anthropic/claude-sonnet-4-6"}), 400)
            self.assertFalse(SyntheticJob.objects.exists())
            self.assertEqual(self._submit(persona_llm={"provider": "openrouter", "model_identifier": "anthropic/claude-sonnet-4.6"}), 202)
        self.assertEqual(SyntheticJob.objects.get().persona_llm["provider"], "openrouter")

    @override_settings(OPENROUTER_API_KEY="", PERSONA_LLM_PROVIDER="openrouter", PERSONA_ROLEPLAYING_LLM="anthropic/claude-sonnet-4.6")
    def test_an_openrouter_persona_from_settings_needs_the_key(self) -> None:
        self.assertEqual(self._submit(), 400)
        self.assertFalse(SyntheticJob.objects.exists())

    @override_settings(ANTHROPIC_THINKING_TYPE="adaptive", ANTHROPIC_THINKING_EFFORT="high")
    def test_an_explicit_effort_is_stored_as_given(self) -> None:
        for effort in ("Low", "none"):
            with self.subTest(effort=effort):
                SyntheticJob.objects.all().delete()
                self._submit(persona_llm={"provider": "anthropic", "model_identifier": "claude-sonnet-5", "effort": effort})
                self.assertEqual(SyntheticJob.objects.get().persona_llm["effort"], effort.lower())

    @override_settings(ANTHROPIC_THINKING_TYPE="disabled", ANTHROPIC_THINKING_EFFORT="high")
    def test_an_omitted_effort_is_resolved_from_the_settings_at_creation(self) -> None:
        self.assertEqual(self._submit(), 202)
        self.assertEqual(SyntheticJob.objects.get().persona_llm["effort"], "none")

    def test_an_unknown_effort_is_rejected(self) -> None:
        status = self._submit(persona_llm={"provider": "anthropic", "model_identifier": "x", "effort": "max"})
        self.assertEqual(status, 422)
        self.assertFalse(SyntheticJob.objects.exists())

    def test_an_unknown_provider_is_rejected(self) -> None:
        status = self._submit(persona_llm={"provider": "gemini", "model_identifier": "x"})
        self.assertEqual(status, 422)
        self.assertFalse(SyntheticJob.objects.exists())
