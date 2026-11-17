"""OpenAI judge calls: reasoning models get their effort, a JSON schema verdict, no temperature and max_completion_tokens."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import instructor
from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, override_settings

from careerbench_runner.evals.schemas import JudgeVerdict
from careerbench_runner.llm.anthropic_client import THINKING_MAX_TOKENS
from careerbench_runner.llm.factory import create_llm_client
from careerbench_runner.llm.openai_client import OpenAIClient
from careerbench_runner.llm.openrouter_client import OpenRouterClient
from careerbench_runner.llm.tests.test_ratelimit import make_guard


def structured_kwargs(client: OpenAIClient) -> dict:
    completion = SimpleNamespace(
        usage=SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=40,
            prompt_tokens_details=SimpleNamespace(cached_tokens=10),
            completion_tokens_details=SimpleNamespace(reasoning_tokens=15),
        )
    )
    create = AsyncMock(return_value=(JudgeVerdict(passed=True, reasoning="greets the learner"), completion))
    with patch.object(client._instructor.chat.completions, "create_with_completion", create):
        verdict, usage = async_to_sync(client.generate_structured)(
            "grade this", "judge-model", JudgeVerdict, temperature=0.1, max_tokens=2000
        )
    assert verdict.passed
    assert usage.reasoning_tokens == 15
    assert usage.output_tokens == 40
    assert usage.input_tokens == 90
    return create.call_args.kwargs


@override_settings(OPENAI_API_KEY="sk-test", OPENROUTER_API_KEY="or-test")
class OpenAIStructuredTests(SimpleTestCase):
    def test_with_an_effort_it_is_called_as_a_reasoning_model(self) -> None:
        client = OpenAIClient(reasoning_effort="medium", rate_limits=make_guard()[0])
        self.assertEqual(client._instructor.mode, instructor.Mode.JSON_SCHEMA)
        kwargs = structured_kwargs(client)
        self.assertEqual(kwargs["reasoning_effort"], "medium")
        self.assertEqual(kwargs["max_completion_tokens"], THINKING_MAX_TOKENS)
        self.assertNotIn("temperature", kwargs)
        self.assertNotIn("max_tokens", kwargs)

    def test_without_an_effort_it_keeps_the_temperature(self) -> None:
        for effort in (None, "none"):
            client = OpenAIClient(reasoning_effort=effort, rate_limits=make_guard()[0])
            self.assertEqual(client._instructor.mode, instructor.Mode.TOOLS)
            kwargs = structured_kwargs(client)
            self.assertEqual(kwargs["temperature"], 0.1)
            self.assertEqual(kwargs["max_completion_tokens"], 2000)
            self.assertNotIn("reasoning_effort", kwargs)
            self.assertNotIn("max_tokens", kwargs)

    def test_the_factory_passes_the_judges_effort(self) -> None:
        self.assertEqual(create_llm_client("openai", thinking_effort="high").reasoning_effort, "high")

    def test_openrouter_keeps_its_own_arguments(self) -> None:
        client = OpenRouterClient(reasoning_effort="high", rate_limits=make_guard()[0])
        self.assertEqual(client._instructor.mode, instructor.Mode.TOOLS)
        kwargs = structured_kwargs(client)
        self.assertEqual(kwargs["temperature"], 0.1)
        self.assertEqual(kwargs["max_tokens"], 2000)
        self.assertNotIn("max_completion_tokens", kwargs)
