"""Anthropic client must not forward ``temperature`` (removed in anthropic>=1.0)."""
from __future__ import annotations

import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anthropic
from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, override_settings
from pydantic import BaseModel

from careerbench_runner.llm.anthropic_client import THINKING_MAX_TOKENS, AnthropicClient
from careerbench_runner.llm.errors import AnthropicError


class Verdict(BaseModel):
    passed: bool
    reasoning: str


class AnthropicKwargsTests(SimpleTestCase):
    def test_installed_sdk_has_no_temperature_parameter(self) -> None:
        params = inspect.signature(anthropic.resources.messages.AsyncMessages.create).parameters
        self.assertNotIn("temperature", params)

    def test_completion_kwargs_never_include_temperature(self) -> None:
        for thinking_type in ("adaptive", "enabled", "disabled"):
            client = AnthropicClient(api_key="test", thinking_type=thinking_type)
            kwargs = client._thinking_kwargs(temperature=0.3, max_tokens=500)
            self.assertNotIn("temperature", kwargs, thinking_type)
            self.assertIn("max_tokens", kwargs)

    def test_structured_call_uses_the_output_format_not_a_forced_tool(self) -> None:
        client = AnthropicClient(api_key="test", thinking_type="disabled")
        parse = AsyncMock(
            return_value=SimpleNamespace(
                parsed_output=Verdict(passed=True, reasoning="ok"),
                usage=SimpleNamespace(input_tokens=10, output_tokens=20, cache_read_input_tokens=2),
            )
        )
        with patch.object(client._client.messages, "parse", parse):
            verdict, usage = async_to_sync(client.generate_structured)(
                "judge this", "claude-test", Verdict, temperature=0.1, max_tokens=123
            )
        self.assertTrue(verdict.passed)
        self.assertEqual((usage.input_tokens, usage.output_tokens, usage.cache_read_input_tokens, usage.reasoning_tokens), (10, 20, 2, 0))
        kwargs = parse.call_args.kwargs
        self.assertNotIn("temperature", kwargs)
        self.assertNotIn("tool_choice", kwargs)
        self.assertNotIn("thinking", kwargs)
        self.assertEqual(kwargs["max_tokens"], 123)
        self.assertIs(kwargs["output_format"], Verdict)

    def test_structured_call_carries_the_thinking_effort(self) -> None:
        client = AnthropicClient(api_key="test", thinking_type="adaptive", thinking_effort="low")
        parse = AsyncMock(return_value=SimpleNamespace(parsed_output=Verdict(passed=True, reasoning="ok"), usage=None))
        with patch.object(client._client.messages, "parse", parse):
            async_to_sync(client.generate_structured)("judge this", "claude-test", Verdict)
        kwargs = parse.call_args.kwargs
        self.assertEqual(kwargs["thinking"], {"type": "adaptive"})
        self.assertEqual(kwargs["output_config"], {"effort": "low"})
        self.assertEqual(kwargs["max_tokens"], THINKING_MAX_TOKENS)

    def test_a_reply_without_structured_output_is_an_error(self) -> None:
        client = AnthropicClient(api_key="test", thinking_type="disabled", max_retries=1)
        parse = AsyncMock(return_value=SimpleNamespace(parsed_output=None, usage=None))
        with patch.object(client._client.messages, "parse", parse):
            with self.assertRaises(AnthropicError):
                async_to_sync(client.generate_structured)("judge this", "claude-test", Verdict)

    @override_settings(ANTHROPIC_API_KEY="test")
    def test_per_judge_effort_enables_adaptive_thinking(self) -> None:
        from careerbench_runner.llm.factory import create_llm_client

        client = create_llm_client("anthropic", thinking_effort="low")
        self.assertEqual(client.thinking_type, "adaptive")
        self.assertEqual(client.thinking_effort, "low")
        kwargs = client._thinking_kwargs(temperature=0.1, max_tokens=500)
        self.assertEqual(kwargs["thinking"], {"type": "adaptive"})
        self.assertEqual(kwargs["output_config"], {"effort": "low"})
