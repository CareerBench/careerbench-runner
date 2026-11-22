"""OpenRouter persona client: its key, its reasoning knobs, and the persona check at submission."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, override_settings

from careerbench_runner.llm.anthropic_client import THINKING_MAX_TOKENS
from careerbench_runner.llm.config import check_persona_llm
from careerbench_runner.llm.factory import create_llm_client
from careerbench_runner.llm.openrouter_client import OpenRouterClient
from careerbench_runner.llm.tests.test_ratelimit import make_guard

MODELS_URL = "careerbench_runner.llm.openrouter_client.httpx.get"
OPENROUTER = dict(OPENROUTER_API_KEY="or-test", OPENROUTER_BASE_URL="https://openrouter.test/api/v1")


def chat_reply(content: str, finish_reason: str = "stop"):
    return SimpleNamespace(
        choices=[SimpleNamespace(finish_reason=finish_reason, message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            prompt_tokens_details=None,
            completion_tokens_details=None,
        ),
    )


def models_response(*ids: str) -> httpx.Response:
    return httpx.Response(200, json={"data": [{"id": i} for i in ids]}, request=httpx.Request("GET", "https://openrouter.test/models"))


@override_settings(**OPENROUTER, ANTHROPIC_THINKING_TYPE="adaptive", ANTHROPIC_THINKING_EFFORT="high")
class OpenRouterClientTests(SimpleTestCase):
    def complete(self, client: OpenRouterClient, create: AsyncMock) -> str:
        with patch.object(client._client.chat.completions, "create", create), \
             patch("careerbench_runner.llm.openai_client.asyncio.sleep", new=AsyncMock()):
            text, _usage = async_to_sync(client.generate_completion)(
                "play the learner", "anthropic/claude-sonnet-4.6"
            )
            return text

    def test_the_factory_builds_it_against_openrouter(self) -> None:
        client = create_llm_client("openrouter")
        self.assertIsInstance(client, OpenRouterClient)
        self.assertEqual(client.provider, "openrouter")
        self.assertEqual(client.api_key, "or-test")
        self.assertEqual(str(client._client.base_url), "https://openrouter.test/api/v1/")

    @override_settings(OPENROUTER_API_KEY="", OPENAI_API_KEY="sk-openai")
    def test_it_needs_its_own_key_and_never_falls_back_to_openai(self) -> None:
        with self.assertRaisesMessage(ValueError, "OPENROUTER_API_KEY"):
            OpenRouterClient()

    def test_reasoning_follows_the_anthropic_thinking_settings(self) -> None:
        client = OpenRouterClient(rate_limits=make_guard()[0])
        create = AsyncMock(return_value=chat_reply("hey, i need help with my resume"))
        self.assertEqual(self.complete(client, create), "hey, i need help with my resume")
        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs["extra_body"], {"reasoning": {"effort": "high"}})
        self.assertEqual(kwargs["max_tokens"], THINKING_MAX_TOKENS)
        self.assertEqual(kwargs["temperature"], 0.7)

    @override_settings(ANTHROPIC_THINKING_TYPE="disabled")
    def test_with_thinking_disabled_no_reasoning_is_requested(self) -> None:
        client = OpenRouterClient(rate_limits=make_guard()[0])
        create = AsyncMock(return_value=chat_reply("hi"))
        self.complete(client, create)
        kwargs = create.call_args.kwargs
        self.assertNotIn("extra_body", kwargs)
        self.assertEqual(kwargs["max_tokens"], 500)


@override_settings(**OPENROUTER)
class CheckPersonaLLMTests(SimpleTestCase):
    def test_an_anthropic_persona_is_not_checked(self) -> None:
        with patch(MODELS_URL) as get:
            check_persona_llm({"provider": "anthropic", "model_identifier": "claude-sonnet-4-6"})
        get.assert_not_called()

    def test_an_openrouter_model_it_serves_passes(self) -> None:
        with patch(MODELS_URL, return_value=models_response("anthropic/claude-sonnet-4.6")):
            check_persona_llm({"provider": "openrouter", "model_identifier": "anthropic/claude-sonnet-4.6"})

    def test_an_openrouter_model_it_does_not_serve_fails(self) -> None:
        with patch(MODELS_URL, return_value=models_response("anthropic/claude-sonnet-4.6")):
            with self.assertRaisesMessage(ValueError, "does not serve a model called 'claude-sonnet-4-6'"):
                check_persona_llm({"provider": "openrouter", "model_identifier": "claude-sonnet-4-6"})

    @override_settings(OPENROUTER_API_KEY="")
    def test_an_openrouter_persona_needs_the_key(self) -> None:
        with self.assertRaisesMessage(ValueError, "OPENROUTER_API_KEY is not set"):
            check_persona_llm({"provider": "openrouter", "model_identifier": "anthropic/claude-sonnet-4.6"})
