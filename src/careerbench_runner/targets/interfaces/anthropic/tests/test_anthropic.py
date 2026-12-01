"""The anthropic interface: target creation, the session's history, thinking, usage, cost and errors."""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import anthropic
import httpx
from asgiref.sync import async_to_sync
from django.test import Client, SimpleTestCase, TestCase, override_settings
from rest_framework_api_key.models import APIKey

from careerbench_runner.content.models import GoalDefinition, Persona
from careerbench_runner.conversation.runner import ConversationRunner
from careerbench_runner.jobs.enums import TranscriptStatus
from careerbench_runner.jobs.models import SyntheticJob, Transcript
from careerbench_runner.llm.anthropic_client import THINKING_MAX_TOKENS
from careerbench_runner.targets.interfaces.anthropic.interface import AnthropicInterface, list_models
from careerbench_runner.targets.interfaces.anthropic.models import AnthropicAdvisor
from careerbench_runner.targets.interfaces.anthropic.session import AnthropicSession
from careerbench_runner.targets.interfaces.openrouter.prompts import DEFAULT_SYSTEM_PROMPT
from careerbench_runner.targets.interfaces.openrouter.tests.test_openrouter import FakePersonaLLM, NoLimits
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.protocol import AdvisorError, SessionConnectError
from careerbench_runner.targets.testing import TargetInterfaceContract, TargetSessionContract

MODEL = "claude-sonnet-4-6"
SDK_CLIENT = "careerbench_runner.targets.interfaces.anthropic.interface.anthropic.Anthropic"


def message(text="Tell me more.", *, stop_reason="end_turn", thinking=False):
    content = [SimpleNamespace(type="text", text=text)]
    if thinking:
        content.insert(0, SimpleNamespace(type="thinking", thinking="Let me think."))
    return SimpleNamespace(
        id="msg-1",
        model=MODEL,
        stop_reason=stop_reason,
        content=content,
        usage=SimpleNamespace(input_tokens=100, output_tokens=20, cache_read_input_tokens=40),
    )


def status_error(status: int) -> anthropic.APIStatusError:
    response = httpx.Response(status, request=httpx.Request("POST", "https://anthropic.test/v1/messages"))
    return anthropic.APIStatusError(f"status {status}", response=response, body=None)


class FakeClient:
    """Answers with queued replies (or raises queued errors) and records each request."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies) or [message()]
        self.requests: list[dict] = []
        self.closed = 0
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs):
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def close(self) -> None:
        self.closed += 1


def make_transcript(effort: str = "none", **advisor) -> Transcript:
    target = Target.objects.create(name=f"an-{uuid.uuid4().hex[:6]}", interface="anthropic", url="https://anthropic.test")
    AnthropicAdvisor.objects.create(target=target, model=MODEL, effort=effort, **advisor)
    job = SyntheticJob.objects.create(name="j", target=target)
    persona = Persona.objects.create(user_persona="A learner.", slug=f"p-{uuid.uuid4().hex[:6]}")
    goal = GoalDefinition.objects.create(
        content_id=uuid.uuid4(), slug=f"g-{uuid.uuid4().hex[:6]}", name="Explore", body="Explore.", content_hash="h"
    )
    return Transcript.objects.create(parent_job=job, persona=persona, goal=goal)


class AnthropicInterfaceContractTests(TargetInterfaceContract, SimpleTestCase):
    interface_class = AnthropicInterface


class AnthropicSessionContractTests(TargetSessionContract, TestCase):
    def make_session(self) -> AnthropicSession:
        return AnthropicSession(make_transcript(), client=FakeClient(), rate_limits=NoLimits())


@override_settings(ANTHROPIC_ADVISOR_MAX_RETRIES=3, PERSONA_BACKOFF_INITIAL_SECONDS=0, PERSONA_BACKOFF_MAX_SECONDS=0)
class AnthropicSessionTests(TestCase):
    def run_turns(self, session: AnthropicSession, *messages: str):
        async def drive():
            await session.open()
            try:
                return [await session.send_learner_message(m) for m in messages]
            finally:
                await session.close()

        return async_to_sync(drive)()

    def test_history_grows_and_the_system_prompt_is_sent_apart(self) -> None:
        client = FakeClient(message("First."), message("Second."))
        transcript = make_transcript(system_prompt="Be brief.", max_tokens=200)
        self.run_turns(AnthropicSession(transcript, client=client, rate_limits=NoLimits()), "one", "two")

        first, second = client.requests
        self.assertEqual((first["model"], first["system"], first["max_tokens"]), (MODEL, "Be brief.", 200))
        cached_user = [{"type": "text", "text": "one", "cache_control": {"type": "ephemeral"}}]
        self.assertEqual(first["messages"], [{"role": "user", "content": cached_user}])
        self.assertEqual(
            [(m["role"], m["content"]) for m in second["messages"]],
            [
                ("user", "one"),
                ("assistant", "First."),
                ("user", [{"type": "text", "text": "two", "cache_control": {"type": "ephemeral"}}]),
            ],
        )
        self.assertEqual(client.closed, 1)
        transcript.refresh_from_db()
        self.assertEqual(transcript.session_ref["anthropic_model"], MODEL)

    @override_settings(GENERATION_PROMPT_CACHE=False)
    def test_prompt_caching_off_sends_plain_user_strings(self) -> None:
        client = FakeClient(message("First."))
        self.run_turns(AnthropicSession(make_transcript(), client=client, rate_limits=NoLimits()), "one")
        self.assertEqual(client.requests[0]["messages"], [{"role": "user", "content": "one"}])

    def test_effort_none_sends_no_thinking(self) -> None:
        client = FakeClient()
        self.run_turns(AnthropicSession(make_transcript(effort="none"), client=client, rate_limits=NoLimits()), "one")
        request = client.requests[0]
        self.assertNotIn("thinking", request)
        self.assertNotIn("output_config", request)
        self.assertNotIn("temperature", request)
        self.assertEqual(request["system"], DEFAULT_SYSTEM_PROMPT)

    def test_an_effort_turns_on_adaptive_thinking_with_room_for_it(self) -> None:
        client = FakeClient(message("Answer.", thinking=True))
        transcript = make_transcript(effort="high", max_tokens=500)
        (turn,) = self.run_turns(AnthropicSession(transcript, client=client, rate_limits=NoLimits()), "one")
        request = client.requests[0]
        self.assertEqual(request["thinking"], {"type": "adaptive"})
        self.assertEqual(request["output_config"], {"effort": "high"})
        self.assertEqual(request["max_tokens"], 500 + THINKING_MAX_TOKENS)
        self.assertEqual(turn.advisor_text, "Answer.")

    def test_usage_and_cost_come_from_the_pricing_table(self) -> None:
        (turn,) = self.run_turns(AnthropicSession(make_transcript(), client=FakeClient(), rate_limits=NoLimits()), "one")
        self.assertEqual(
            turn.usage_data,
            {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "cached_tokens": 40,
                "cache_write_5m_tokens": 0,
                "cache_write_1h_tokens": 0,
            },
        )
        # claude-sonnet-4-6: $3 input, $0.30 cached input, $15 output per million tokens.
        self.assertAlmostEqual(turn.cost_usd, 0.000612)
        stats = turn.latency_data["token_stats"]
        self.assertEqual((stats["message_id"], stats["stop_reason"], stats["effort"]), ("msg-1", "end_turn", "none"))

    def test_cache_writes_are_counted_in_prompt_tokens_and_priced(self) -> None:
        reply = message()
        reply.usage = SimpleNamespace(
            input_tokens=50,
            output_tokens=20,
            cache_read_input_tokens=40,
            cache_creation_input_tokens=100,
            cache_creation=SimpleNamespace(ephemeral_5m_input_tokens=100, ephemeral_1h_input_tokens=0),
        )
        (turn,) = self.run_turns(
            AnthropicSession(make_transcript(), client=FakeClient(reply), rate_limits=NoLimits()), "one"
        )
        self.assertEqual(turn.usage_data["prompt_tokens"], 150)
        self.assertEqual(turn.usage_data["cache_write_5m_tokens"], 100)
        # 50 input @ $3, 40 cached @ $0.30, 100 write @ 1.25*$3, 20 output @ $15 per MTok.
        self.assertAlmostEqual(turn.cost_usd, 0.000837)

    def test_a_429_holds_the_model_then_retries(self) -> None:
        limits = NoLimits()
        client = FakeClient(status_error(429), message("Back."))
        (turn,) = self.run_turns(AnthropicSession(make_transcript(), client=client, rate_limits=limits), "one")
        self.assertEqual(turn.advisor_text, "Back.")
        self.assertEqual(len(client.requests), 2)
        self.assertEqual([h[:2] for h in limits.hits], [("anthropic", MODEL)])

    def test_a_429_sleeps_locally_when_no_hold_is_stored(self) -> None:
        client = FakeClient(status_error(429), message("Back."))
        with patch(
            "careerbench_runner.targets.interfaces.anthropic.session.asyncio.sleep", new=AsyncMock()
        ) as slept:
            (turn,) = self.run_turns(
                AnthropicSession(make_transcript(), client=client, rate_limits=NoLimits(holds=False)),
                "one",
            )
        self.assertEqual(turn.advisor_text, "Back.")
        slept.assert_awaited()

    def test_server_errors_give_up_after_the_retry_cap(self) -> None:
        client = FakeClient(status_error(529))
        with self.assertRaises(AdvisorError) as caught:
            self.run_turns(AnthropicSession(make_transcript(), client=client, rate_limits=NoLimits()), "one")
        self.assertEqual(len(client.requests), 3)
        self.assertEqual(caught.exception.reason, "api_error")

    def test_a_bad_request_fails_at_once(self) -> None:
        client = FakeClient(status_error(400))
        with self.assertRaises(AdvisorError) as caught:
            self.run_turns(AnthropicSession(make_transcript(), client=client, rate_limits=NoLimits()), "one")
        self.assertEqual(len(client.requests), 1)
        self.assertIn("400", str(caught.exception))

    def test_an_empty_reply_ends_the_conversation(self) -> None:
        with self.assertRaises(AdvisorError):
            self.run_turns(AnthropicSession(make_transcript(), client=FakeClient(message("")), rate_limits=NoLimits()), "one")

    @override_settings(ANTHROPIC_API_KEY="")
    def test_a_missing_key_fails_to_connect(self) -> None:
        with self.assertRaises(SessionConnectError) as caught:
            self.run_turns(AnthropicSession(make_transcript(), rate_limits=NoLimits()), "one")
        self.assertEqual(caught.exception.reason, "anthropic_unconfigured")


def sdk_client(retrieve_error: Exception | None = None) -> MagicMock:
    client = MagicMock()
    if retrieve_error is not None:
        client.models.retrieve.side_effect = retrieve_error
    return client


def not_found() -> anthropic.NotFoundError:
    response = httpx.Response(404, request=httpx.Request("GET", "https://anthropic.test/v1/models/x"))
    return anthropic.NotFoundError("not found", response=response, body=None)


@override_settings(ANTHROPIC_API_KEY="test-key", ANTHROPIC_BASE_URL="https://anthropic.test")
class AnthropicTargetApiTests(TestCase):
    def setUp(self) -> None:
        _, key = APIKey.objects.create_key(name="tests")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")

    def create(self, options, name="an-1", client=None):
        client = client or sdk_client()
        with patch(SDK_CLIENT, return_value=client):
            resp = self.client.post(
                "/api/targets",
                data=json.dumps({"name": name, "interface": "anthropic", "options": options}),
                content_type="application/json",
            )
        return resp, client

    def test_a_target_is_ready_and_shows_its_settings(self) -> None:
        resp, client = self.create({"model": MODEL, "effort": "low"})
        self.assertEqual(resp.status_code, 201, resp.content)
        body = resp.json()
        self.assertEqual((body["status"], body["url"]), ("ready", "https://anthropic.test"))
        self.assertEqual(
            body["details"], {"model": MODEL, "system_prompt": DEFAULT_SYSTEM_PROMPT, "max_tokens": 1024, "effort": "low"}
        )
        client.models.retrieve.assert_called_once_with(MODEL)

    def test_effort_is_required(self) -> None:
        resp, client = self.create({"model": MODEL})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("effort must be one of none, low, medium, high", resp.json()["detail"])
        client.models.retrieve.assert_not_called()
        self.assertFalse(Target.objects.exists())

    def test_temperature_is_refused_with_a_pointer_to_effort(self) -> None:
        resp, _ = self.create({"model": MODEL, "effort": "none", "temperature": 0.7})
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("take no temperature", resp.json()["detail"])

    def test_bad_options_are_a_400_and_create_nothing(self) -> None:
        for options in ({"effort": "none"}, {"model": "", "effort": "none"}, {"model": MODEL, "effort": "max"}, {"model": MODEL, "effort": "none", "max_tokens": 0}):
            with self.subTest(options=options):
                resp, _ = self.create(options)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("Invalid options for anthropic", resp.json()["detail"])
        self.assertFalse(Target.objects.exists())

    def test_an_unknown_model_is_a_400(self) -> None:
        resp, _ = self.create({"model": "claude-typo", "effort": "none"}, client=sdk_client(not_found()))
        self.assertEqual(resp.status_code, 400)
        self.assertIn("does not serve", resp.json()["detail"])
        self.assertFalse(Target.objects.exists())

    def test_an_unreachable_api_is_a_400(self) -> None:
        down = anthropic.APIConnectionError(request=httpx.Request("GET", "https://anthropic.test/v1/models/x"))
        resp, _ = self.create({"model": MODEL, "effort": "none"}, client=sdk_client(down))
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Could not check", resp.json()["detail"])

    @override_settings(ANTHROPIC_API_KEY="")
    def test_a_missing_key_is_a_400(self) -> None:
        resp, client = self.create({"model": MODEL, "effort": "none"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("ANTHROPIC_API_KEY", resp.json()["detail"])
        client.models.retrieve.assert_not_called()


@override_settings(ANTHROPIC_API_KEY="test-key", ANTHROPIC_BASE_URL="https://anthropic.test")
class AnthropicModelListTests(SimpleTestCase):
    def test_every_listed_model_comes_back_with_its_display_name(self) -> None:
        client = MagicMock()
        client.models.list.return_value = [
            SimpleNamespace(id="claude-opus-4-6", display_name="Claude Opus 4.6"),
            SimpleNamespace(id=MODEL, display_name="Claude Sonnet 4.6"),
        ]
        with patch(SDK_CLIENT, return_value=client):
            models = list_models()
        self.assertEqual(models, [("claude-opus-4-6", "Claude Opus 4.6"), (MODEL, "Claude Sonnet 4.6")])
        client.close.assert_called_once()

    def test_a_failed_listing_raises_the_sdk_error(self) -> None:
        client = MagicMock()
        client.models.list.side_effect = anthropic.APIConnectionError(
            request=httpx.Request("GET", "https://anthropic.test/v1/models")
        )
        with patch(SDK_CLIENT, return_value=client), self.assertRaises(anthropic.APIError):
            list_models()
        client.close.assert_called_once()


class AnthropicConversationTests(TestCase):
    def test_a_conversation_completes_and_costs_its_tokens(self) -> None:
        transcript = make_transcript()
        client = FakeClient(message("What kind of job?"), message("Good luck."))
        runner = ConversationRunner(
            transcript, llm_client=FakePersonaLLM(), session_kwargs={"client": client, "rate_limits": NoLimits()}
        )
        runner.llm_client.end_token = runner.persona.end_token

        async_to_sync(runner.run)()

        transcript.refresh_from_db()
        self.assertEqual(transcript.status, TranscriptStatus.COMPLETED)
        self.assertAlmostEqual(float(transcript.total_cost), 2 * 0.000612)
        self.assertEqual(client.closed, 1)
