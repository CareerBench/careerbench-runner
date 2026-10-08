"""A persona reply cut off at max_tokens is retried, and never returned as a learner message."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, override_settings

from careerbench_runner.llm.anthropic_client import AnthropicClient
from careerbench_runner.llm.errors import AnthropicError, OpenAIError
from careerbench_runner.llm.openai_client import OpenAIClient
from careerbench_runner.llm.tests.test_ratelimit import make_guard


def chat_reply(content: str, finish_reason: str = "stop"):
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish_reason, message=SimpleNamespace(content=content))])


def messages_reply(text: str, stop_reason: str = "end_turn"):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop_reason)


@override_settings(PERSONA_MAX_RETRIES=2)
class OpenAITruncationTests(SimpleTestCase):
    def complete(self, create: AsyncMock) -> str:
        client = OpenAIClient(api_key="test", rate_limits=make_guard()[0])
        with patch.object(client._client.chat.completions, "create", create), \
             patch("careerbench_runner.llm.openai_client.asyncio.sleep", new=AsyncMock()):
            return async_to_sync(client.generate_completion)("play the learner", "gpt-test")

    def test_a_reply_cut_off_at_max_tokens_is_retried(self) -> None:
        create = AsyncMock(side_effect=[chat_reply("hi there, fri", "length"), chat_reply("hi there, friend")])
        self.assertEqual(self.complete(create), "hi there, friend")

    def test_a_reply_still_cut_off_on_the_last_attempt_fails(self) -> None:
        create = AsyncMock(return_value=chat_reply("hi there, fri", "length"))
        with self.assertRaisesMessage(OpenAIError, "reply cut off at max_tokens after retries"):
            self.complete(create)
        self.assertEqual(create.call_count, 2)


@override_settings(PERSONA_MAX_RETRIES=2)
class AnthropicTruncationTests(SimpleTestCase):
    def complete(self, create: AsyncMock) -> str:
        client = AnthropicClient(api_key="test", thinking_type="disabled", rate_limits=make_guard()[0])
        with patch.object(client._client.messages, "create", create), \
             patch("careerbench_runner.llm.anthropic_client.asyncio.sleep", new=AsyncMock()):
            return async_to_sync(client.generate_completion)("play the learner", "claude-test")

    def test_a_reply_cut_off_at_max_tokens_is_retried(self) -> None:
        create = AsyncMock(side_effect=[messages_reply("hi there, fri", "max_tokens"), messages_reply("hi there, friend")])
        self.assertEqual(self.complete(create), "hi there, friend")

    def test_a_reply_still_cut_off_on_the_last_attempt_fails(self) -> None:
        create = AsyncMock(return_value=messages_reply("hi there, fri", "max_tokens"))
        with self.assertRaisesMessage(AnthropicError, "reply cut off at max_tokens after retries"):
            self.complete(create)
        self.assertEqual(create.call_count, 2)
