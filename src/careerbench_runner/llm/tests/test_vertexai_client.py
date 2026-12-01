"""Vertex AI judge calls: a JSON schema verdict, room for Gemini's thinking, retries on empty or cut-off replies."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, override_settings
from pydantic import ValidationError

from careerbench_runner.evals.schemas import JudgeSpecSchema, JudgeVerdict
from careerbench_runner.evals.services import normalize_judges
from careerbench_runner.llm.anthropic_client import THINKING_MAX_TOKENS
from careerbench_runner.llm.errors import VertexAIError
from careerbench_runner.llm.factory import create_llm_client
from careerbench_runner.llm.retry import is_rate_limit_error
from careerbench_runner.llm.tests.test_ratelimit import make_guard
from careerbench_runner.llm.vertexai_client import SCOPES, VertexAIClient, vertexai_credentials, vertexai_sdk_client


@override_settings(JUDGE_PANEL=[], VERTEXAI_JUDGES_ENABLED=False)
class VertexAIDisabledTests(SimpleTestCase):
    def test_a_judge_spec_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            JudgeSpecSchema(provider="vertexai", model_identifier="gemini-2.5-pro")

    def test_a_panel_from_settings_is_rejected(self) -> None:
        with override_settings(JUDGE_PANEL=[
            {"provider": "anthropic", "model_identifier": "claude-opus-4-6"},
            {"provider": "vertexai", "model_identifier": "gemini-2.5-pro"},
        ]), self.assertRaisesMessage(ValueError, "disabled"):
            normalize_judges(None)


def reply(text: str, finish: str = "STOP"):
    return SimpleNamespace(text=text, candidates=[SimpleNamespace(finish_reason=f"FinishReason.{finish}")])


def client_with(*replies) -> tuple[VertexAIClient, AsyncMock]:
    generate = AsyncMock(side_effect=list(replies))
    sdk = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate), aclose=AsyncMock()))
    return VertexAIClient(sdk_client=sdk, max_retries=2, rate_limits=make_guard()[0]), generate


@patch("careerbench_runner.llm.vertexai_client.asyncio.sleep", new=AsyncMock())
class VertexAIStructuredTests(SimpleTestCase):
    def test_the_verdict_schema_is_the_response_format(self) -> None:
        client, generate = client_with(reply(json.dumps({"passed": True, "reasoning": "greets the learner"})))
        verdict = async_to_sync(client.generate_structured)("grade this", "gemini-2.5-pro", JudgeVerdict, temperature=0.1, max_tokens=2000)
        self.assertEqual(verdict, JudgeVerdict(passed=True, reasoning="greets the learner"))
        kwargs = generate.call_args.kwargs
        self.assertEqual((kwargs["model"], kwargs["contents"]), ("gemini-2.5-pro", "grade this"))
        config = kwargs["config"]
        self.assertEqual(config["response_mime_type"], "application/json")
        self.assertEqual(config["response_json_schema"], JudgeVerdict.model_json_schema())
        self.assertEqual(config["temperature"], 0.1)
        self.assertEqual(config["max_output_tokens"], THINKING_MAX_TOKENS)

    def test_an_empty_or_cut_off_reply_is_retried(self) -> None:
        good = reply(json.dumps({"passed": False, "reasoning": "no next step"}))
        for bad in (reply(""), reply('{"passed": fal', finish="MAX_TOKENS")):
            client, generate = client_with(bad, good)
            verdict = async_to_sync(client.generate_structured)("grade this", "gemini-2.5-pro", JudgeVerdict)
            self.assertFalse(verdict.passed)
            self.assertEqual(generate.await_count, 2)

    def test_it_gives_up_after_the_last_attempt(self) -> None:
        client, _ = client_with(reply(""), reply(""))
        with self.assertRaisesMessage(VertexAIError, "empty response"):
            async_to_sync(client.generate_structured)("grade this", "gemini-2.5-pro", JudgeVerdict)

    def test_a_reply_off_the_schema_is_an_error(self) -> None:
        client, _ = client_with(reply(json.dumps({"verdict": "yes"})))
        with self.assertRaisesMessage(VertexAIError, "did not match JudgeVerdict"):
            async_to_sync(client.generate_structured)("grade this", "gemini-2.5-pro", JudgeVerdict)

    def test_a_google_429_counts_as_a_rate_limit(self) -> None:
        self.assertTrue(is_rate_limit_error(SimpleNamespace(code=429)))
        self.assertFalse(is_rate_limit_error(SimpleNamespace(code=400)))


class VertexAISetupTests(SimpleTestCase):
    @override_settings(VERTEXAI_PROJECT_ID="", VERTEXAI_CREDENTIALS_JSON="")
    def test_a_project_is_required(self) -> None:
        with self.assertRaisesMessage(ValueError, "VERTEXAI_PROJECT_ID is required"):
            vertexai_sdk_client()

    @override_settings(VERTEXAI_PROJECT_ID="proj", VERTEXAI_LOCATION="us-central1", VERTEXAI_CREDENTIALS_JSON="")
    def test_the_sdk_client_is_on_vertex_with_application_default_credentials(self) -> None:
        with patch("google.genai.Client") as genai_client:
            vertexai_sdk_client()
        genai_client.assert_called_once_with(vertexai=True, project="proj", location="us-central1", credentials=None)

    @override_settings(VERTEXAI_CREDENTIALS_JSON=json.dumps({"type": "service_account", "client_email": "judge@proj"}))
    def test_the_service_account_json_becomes_credentials(self) -> None:
        with patch("google.oauth2.service_account.Credentials.from_service_account_info") as from_info:
            vertexai_credentials()
        from_info.assert_called_once_with({"type": "service_account", "client_email": "judge@proj"}, scopes=SCOPES)

    @override_settings(VERTEXAI_JUDGES_ENABLED=False)
    def test_the_factory_refuses_vertexai_while_disabled(self) -> None:
        with self.assertRaisesMessage(ValueError, "disabled"):
            create_llm_client("vertexai")

    @override_settings(VERTEXAI_JUDGES_ENABLED=True)
    def test_the_factory_builds_a_vertexai_client(self) -> None:
        with patch("careerbench_runner.llm.vertexai_client.vertexai_sdk_client", return_value=Mock()):
            self.assertIsInstance(create_llm_client("vertexai"), VertexAIClient)


@override_settings(JUDGE_PANEL=[], VERTEXAI_JUDGES_ENABLED=True)
class VertexAIJudgeSpecTests(SimpleTestCase):
    def test_vertexai_is_an_additional_judge_next_to_an_anthropic_one(self) -> None:
        panel = normalize_judges([
            JudgeSpecSchema(provider="anthropic", model_identifier="claude-opus-4-6"),
            JudgeSpecSchema(provider="VertexAI", model_identifier="gemini-2.5-pro"),
        ])
        self.assertEqual([j["provider"] for j in panel], ["anthropic", "vertexai"])

    def test_a_vertexai_judge_alone_is_rejected(self) -> None:
        with self.assertRaisesMessage(ValueError, "needs an anthropic judge"):
            normalize_judges([JudgeSpecSchema(provider="vertexai", model_identifier="gemini-2.5-pro")])

    def test_a_vertexai_judge_takes_no_effort(self) -> None:
        with self.assertRaises(ValidationError):
            JudgeSpecSchema(provider="vertexai", model_identifier="gemini-2.5-pro", effort="high")
