"""Provider clients: a 429 becomes a shared hold, other errors sleep locally."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anthropic
import httpx
import openai
from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, override_settings
from pydantic import BaseModel

from careerbench_runner.llm.anthropic_client import AnthropicClient
from careerbench_runner.llm.errors import AnthropicError, OpenAIError
from careerbench_runner.llm.openai_client import OpenAIClient
from careerbench_runner.llm.tests.test_ratelimit import BrokenRedis, make_guard


class Verdict(BaseModel):
    passed: bool
    reasoning: str


def parsed(verdict):
    return SimpleNamespace(parsed_output=verdict, usage=None)


def with_completion(verdict):
    return verdict, SimpleNamespace(usage=None)


def rate_limit_error(cls, retry_after: str = "3"):
    response = httpx.Response(
        429, headers={"retry-after": retry_after}, request=httpx.Request("POST", "http://provider.test")
    )
    return cls("rate limited", response=response, body=None)


@override_settings(PERSONA_MAX_RETRY_AFTER_SECONDS=60.0, PERSONA_MAX_RETRIES=3)
class AnthropicBackoffTests(SimpleTestCase):
    def test_429_sets_shared_hold_and_next_attempt_waits_it_out(self) -> None:
        guard, clock = make_guard()
        client = AnthropicClient(api_key="test", thinking_type="disabled", max_retries=3, rate_limits=guard)
        create = AsyncMock(
            side_effect=[rate_limit_error(anthropic.RateLimitError), parsed(Verdict(passed=True, reasoning="ok"))]
        )
        with patch.object(client._client.messages, "parse", create), \
             patch("careerbench_runner.llm.base.asyncio.sleep", new=AsyncMock()) as local_sleep:
            verdict, _usage = async_to_sync(client.generate_structured)("judge", "claude-x", Verdict)

        self.assertTrue(verdict.passed)
        self.assertEqual(create.call_count, 2)
        local_sleep.assert_not_awaited()
        self.assertEqual(clock.slept, [3.0], "the retry waited on the shared hold, not a private sleep")
        counts = guard.drain_counters()[("anthropic", "claude-x")]
        self.assertEqual((counts.hits, counts.wait_seconds), (1, 3.0))

    def test_429_sleeps_locally_when_the_shared_hold_is_disabled(self) -> None:
        guard, clock = make_guard()
        guard.enabled = False
        client = AnthropicClient(api_key="test", thinking_type="disabled", max_retries=3, rate_limits=guard)
        create = AsyncMock(
            side_effect=[rate_limit_error(anthropic.RateLimitError), parsed(Verdict(passed=True, reasoning="ok"))]
        )
        with patch.object(client._client.messages, "parse", create), \
             patch("careerbench_runner.llm.base.asyncio.sleep", new=AsyncMock()) as local_sleep:
            async_to_sync(client.generate_structured)("judge", "claude-x", Verdict)

        local_sleep.assert_awaited()
        self.assertEqual(clock.slept, [])
        self.assertIsNone(guard.hold_until("anthropic", "claude-x"))

    def test_429_sleeps_locally_when_redis_is_down(self) -> None:
        guard, clock = make_guard(client=BrokenRedis())
        client = AnthropicClient(api_key="test", thinking_type="disabled", max_retries=3, rate_limits=guard)
        create = AsyncMock(
            side_effect=[rate_limit_error(anthropic.RateLimitError), parsed(Verdict(passed=True, reasoning="ok"))]
        )
        with patch.object(client._client.messages, "parse", create), \
             patch("careerbench_runner.llm.base.asyncio.sleep", new=AsyncMock()) as local_sleep:
            async_to_sync(client.generate_structured)("judge", "claude-x", Verdict)

        local_sleep.assert_awaited()
        self.assertEqual(clock.slept, [])

    def test_other_errors_sleep_locally_without_a_hold(self) -> None:
        guard, clock = make_guard()
        client = AnthropicClient(api_key="test", thinking_type="disabled", max_retries=3, rate_limits=guard)
        create = AsyncMock(side_effect=[RuntimeError("boom"), parsed(Verdict(passed=False, reasoning="no"))])
        with patch.object(client._client.messages, "parse", create), \
             patch("careerbench_runner.llm.base.asyncio.sleep", new=AsyncMock()) as local_sleep:
            async_to_sync(client.generate_structured)("judge", "claude-x", Verdict)

        local_sleep.assert_awaited_once()
        self.assertIsNone(guard.hold_until("anthropic", "claude-x"))
        self.assertEqual(clock.slept, [])
        self.assertEqual(guard.drain_counters(), {})

    def test_exhausted_retries_raise_the_provider_error(self) -> None:
        guard, _ = make_guard()
        client = AnthropicClient(api_key="test", thinking_type="disabled", max_retries=2, rate_limits=guard)
        create = AsyncMock(side_effect=rate_limit_error(anthropic.RateLimitError, "1"))
        with patch.object(client._client.messages, "parse", create):
            with self.assertRaises(AnthropicError):
                async_to_sync(client.generate_structured)("judge", "claude-x", Verdict)
        self.assertEqual(create.call_count, 2)
        self.assertEqual(guard.drain_counters()[("anthropic", "claude-x")].hits, 1, "no hold after the last attempt")

    def test_completion_waits_for_a_hold_another_worker_set(self) -> None:
        guard, clock = make_guard()
        guard.record_hit("anthropic", "claude-x", 7.0)  # some other worker saw the 429
        client = AnthropicClient(api_key="test", thinking_type="disabled", rate_limits=guard)
        message = AsyncMock(
            return_value=SimpleNamespace(
                content=[SimpleNamespace(type="text", text="hi")],
                stop_reason="end_turn",
                usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0),
            )
        )
        with patch.object(client._client.messages, "create", message):
            text, _usage = async_to_sync(client.generate_completion)("say hi", "claude-x")
        self.assertEqual(text, "hi")
        self.assertEqual(clock.slept, [7.0])


@override_settings(PERSONA_MAX_RETRY_AFTER_SECONDS=60.0, PERSONA_MAX_RETRIES=3)
class OpenAIBackoffTests(SimpleTestCase):
    def test_429_sets_shared_hold(self) -> None:
        guard, clock = make_guard()
        client = OpenAIClient(api_key="test", max_retries=3, rate_limits=guard)
        create = AsyncMock(
            side_effect=[rate_limit_error(openai.RateLimitError, "2"), with_completion(Verdict(passed=True, reasoning="ok"))]
        )
        with patch.object(client._instructor.chat.completions, "create_with_completion", create), \
             patch("careerbench_runner.llm.base.asyncio.sleep", new=AsyncMock()) as local_sleep:
            async_to_sync(client.generate_structured)("judge", "gpt-x", Verdict)
        local_sleep.assert_not_awaited()
        self.assertEqual(clock.slept, [2.0])
        self.assertEqual(guard.drain_counters()[("openai", "gpt-x")].hits, 1)

    def test_exhausted_retries_raise_the_provider_error(self) -> None:
        guard, _ = make_guard()
        client = OpenAIClient(api_key="test", max_retries=1, rate_limits=guard)
        create = AsyncMock(side_effect=rate_limit_error(openai.RateLimitError))
        with patch.object(client._instructor.chat.completions, "create_with_completion", create):
            with self.assertRaises(OpenAIError):
                async_to_sync(client.generate_structured)("judge", "gpt-x", Verdict)


class CloseTests(SimpleTestCase):
    def test_aclose_closes_the_sdk_client(self) -> None:
        for client in (AnthropicClient(api_key="test", thinking_type="disabled", rate_limits=make_guard()[0]),
                       OpenAIClient(api_key="test", rate_limits=make_guard()[0])):
            with patch.object(client._client, "close", new=AsyncMock()) as close:
                async_to_sync(client.aclose)()
            close.assert_awaited_once()
