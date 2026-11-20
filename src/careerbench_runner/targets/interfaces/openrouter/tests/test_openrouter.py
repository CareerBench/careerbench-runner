"""The openrouter interface: target creation, the session's history, usage, cost and errors."""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import openai
from asgiref.sync import async_to_sync
from django.test import Client, SimpleTestCase, TestCase, override_settings
from rest_framework_api_key.models import APIKey

from careerbench_runner.content.models import GoalDefinition, Persona
from careerbench_runner.conversation.runner import ConversationRunner
from careerbench_runner.jobs.enums import MessageRole, TranscriptStatus
from careerbench_runner.jobs.models import Message, SyntheticJob, Transcript
from careerbench_runner.targets.interfaces.openrouter.interface import OpenRouterInterface
from careerbench_runner.targets.interfaces.openrouter.models import OpenRouterAdvisor
from careerbench_runner.targets.interfaces.openrouter.prompts import DEFAULT_SYSTEM_PROMPT
from careerbench_runner.targets.interfaces.openrouter.session import OpenRouterSession
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.protocol import AdvisorError, SessionConnectError
from careerbench_runner.targets.testing import TargetInterfaceContract, TargetSessionContract

MODEL = "vendor/some-model"
MODELS_URL = "careerbench_runner.llm.openrouter_client.httpx.get"


def completion(text="Tell me more.", *, cost=0.0012, finish_reason="stop"):
    return SimpleNamespace(
        id="gen-1",
        model=MODEL,
        provider="SomeHost",
        choices=[SimpleNamespace(finish_reason=finish_reason, message=SimpleNamespace(content=text))],
        usage=SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=20,
            cost=cost,
            prompt_tokens_details=SimpleNamespace(cached_tokens=40),
            completion_tokens_details=SimpleNamespace(reasoning_tokens=5),
        ),
    )


def status_error(status: int) -> openai.APIStatusError:
    response = httpx.Response(status, request=httpx.Request("POST", "https://openrouter.test/chat/completions"))
    return openai.APIStatusError(f"status {status}", response=response, body=None)


class FakeClient:
    """Answers with queued replies (or raises queued errors) and records each request."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies) or [completion()]
        self.requests: list[dict] = []
        self.closed = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def close(self) -> None:
        self.closed += 1


class NoLimits:
    def __init__(self, *, holds: bool = True) -> None:
        self.hits: list[tuple[str, str, float]] = []
        self.holds = holds

    async def wait(self, provider, model) -> float:
        return 0.0

    def record_hit(self, provider, model, hold_seconds) -> bool:
        self.hits.append((provider, model, hold_seconds))
        return self.holds


class FakePersonaLLM:
    provider = "fake"

    def __init__(self) -> None:
        self.end_token = ""
        self.calls = 0

    async def generate_completion(self, prompt, model, temperature, cache_block_ends=None):
        from careerbench_runner.llm.usage import LLMUsage

        self.calls += 1
        text = "hi, i need a job" if self.calls == 1 else f"thanks {self.end_token}"
        return text, LLMUsage()

    async def aclose(self) -> None:
        return None


def make_transcript(**advisor) -> Transcript:
    target = Target.objects.create(name=f"or-{uuid.uuid4().hex[:6]}", interface="openrouter", url="https://openrouter.test")
    OpenRouterAdvisor.objects.create(target=target, model=advisor.pop("model", MODEL), **advisor)
    job = SyntheticJob.objects.create(name="j", target=target)
    persona = Persona.objects.create(user_persona="A learner.", slug=f"p-{uuid.uuid4().hex[:6]}")
    goal = GoalDefinition.objects.create(
        content_id=uuid.uuid4(), slug=f"g-{uuid.uuid4().hex[:6]}", name="Explore", body="Explore.", content_hash="h"
    )
    return Transcript.objects.create(parent_job=job, persona=persona, goal=goal)


class OpenRouterInterfaceContractTests(TargetInterfaceContract, SimpleTestCase):
    interface_class = OpenRouterInterface


class OpenRouterSessionContractTests(TargetSessionContract, TestCase):
    def make_session(self) -> OpenRouterSession:
        return OpenRouterSession(make_transcript(), client=FakeClient(), rate_limits=NoLimits())


@override_settings(OPENROUTER_MAX_RETRIES=3, PERSONA_BACKOFF_INITIAL_SECONDS=0, PERSONA_BACKOFF_MAX_SECONDS=0)
class OpenRouterSessionTests(TestCase):
    def run_turns(self, session: OpenRouterSession, *messages: str):
        async def drive():
            await session.open()
            try:
                return [await session.send_learner_message(m) for m in messages]
            finally:
                await session.close()

        return async_to_sync(drive)()

    def test_history_grows_and_target_settings_are_sent(self) -> None:
        client = FakeClient(completion("First."), completion("Second."))
        transcript = make_transcript(system_prompt="Be brief.", temperature=0.3, max_tokens=200)
        self.run_turns(OpenRouterSession(transcript, client=client, rate_limits=NoLimits()), "one", "two")

        first, second = client.requests
        self.assertEqual((first["model"], first["temperature"], first["max_tokens"]), (MODEL, 0.3, 200))
        self.assertEqual(first["messages"], [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "one"}])
        self.assertEqual(
            [(m["role"], m["content"]) for m in second["messages"]],
            [("system", "Be brief."), ("user", "one"), ("assistant", "First."), ("user", "two")],
        )
        self.assertEqual(client.closed, 1)
        transcript.refresh_from_db()
        self.assertEqual(transcript.session_ref["openrouter_model"], MODEL)

    def test_anthropic_models_cache_the_last_user_turn(self) -> None:
        client = FakeClient(completion("First."), completion("Second."))
        transcript = make_transcript(model="anthropic/claude-sonnet-4.6")
        self.run_turns(OpenRouterSession(transcript, client=client, rate_limits=NoLimits()), "one", "two")
        first, second = client.requests
        self.assertEqual(
            first["messages"][-1]["content"],
            [{"type": "text", "text": "one", "cache_control": {"type": "ephemeral"}}],
        )
        self.assertEqual(second["messages"][1]["content"], "one")
        self.assertEqual(
            second["messages"][-1]["content"],
            [{"type": "text", "text": "two", "cache_control": {"type": "ephemeral"}}],
        )

    def test_unset_knobs_are_left_to_the_provider(self) -> None:
        client = FakeClient()
        self.run_turns(OpenRouterSession(make_transcript(), client=client, rate_limits=NoLimits()), "one")
        self.assertNotIn("temperature", client.requests[0])
        self.assertNotIn("max_tokens", client.requests[0])
        self.assertEqual(client.requests[0]["messages"][0]["content"], DEFAULT_SYSTEM_PROMPT)

    def test_usage_cost_and_stats(self) -> None:
        (turn,) = self.run_turns(OpenRouterSession(make_transcript(), client=FakeClient(), rate_limits=NoLimits()), "one")
        self.assertEqual(turn.advisor_text, "Tell me more.")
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
        self.assertEqual(turn.cost_usd, 0.0012)
        stats = turn.latency_data["token_stats"]
        self.assertEqual((stats["generation_id"], stats["provider"], stats["reasoning_tokens"]), ("gen-1", "SomeHost", 5))
        self.assertIsNone(turn.latency_data["ttft_ms"])
        self.assertGreaterEqual(turn.latency_data["total_duration_ms"], 0)

    def test_a_byok_reply_costs_the_fee_plus_the_provider_bill(self) -> None:
        reply = completion(cost=0.0001)
        reply.usage.is_byok = True
        reply.usage.cost_details = {"upstream_inference_cost": 0.002}  # what the SDK hands back for this extra field
        (turn,) = self.run_turns(OpenRouterSession(make_transcript(), client=FakeClient(reply), rate_limits=NoLimits()), "one")
        self.assertAlmostEqual(turn.cost_usd, 0.0021)
        self.assertTrue(turn.latency_data["token_stats"]["is_byok"])

    def test_a_429_holds_the_model_then_retries(self) -> None:
        limits = NoLimits()
        client = FakeClient(status_error(429), completion("Back."))
        (turn,) = self.run_turns(OpenRouterSession(make_transcript(), client=client, rate_limits=limits), "one")
        self.assertEqual(turn.advisor_text, "Back.")
        self.assertEqual(len(client.requests), 2)
        self.assertEqual([h[:2] for h in limits.hits], [("openrouter", MODEL)])

    def test_a_429_sleeps_locally_when_no_hold_is_stored(self) -> None:
        client = FakeClient(status_error(429), completion("Back."))
        with patch(
            "careerbench_runner.targets.interfaces.openrouter.session.asyncio.sleep", new=AsyncMock()
        ) as slept:
            (turn,) = self.run_turns(
                OpenRouterSession(make_transcript(), client=client, rate_limits=NoLimits(holds=False)),
                "one",
            )
        self.assertEqual(turn.advisor_text, "Back.")
        slept.assert_awaited()

    def test_server_errors_give_up_after_the_retry_cap(self) -> None:
        client = FakeClient(status_error(503))
        with self.assertRaises(AdvisorError) as caught:
            self.run_turns(OpenRouterSession(make_transcript(), client=client, rate_limits=NoLimits()), "one")
        self.assertEqual(len(client.requests), 3)
        self.assertEqual(caught.exception.reason, "api_error")

    def test_out_of_credits_fails_at_once(self) -> None:
        client = FakeClient(status_error(402))
        with self.assertRaises(AdvisorError) as caught:
            self.run_turns(OpenRouterSession(make_transcript(), client=client, rate_limits=NoLimits()), "one")
        self.assertEqual(len(client.requests), 1)
        self.assertIn("402", str(caught.exception))

    def test_empty_or_errored_replies_end_the_conversation(self) -> None:
        for reply in (completion(""), completion("partial", finish_reason="error")):
            with self.subTest(reply=reply.choices[0]), self.assertRaises(AdvisorError):
                self.run_turns(OpenRouterSession(make_transcript(), client=FakeClient(reply), rate_limits=NoLimits()), "one")

    @override_settings(OPENROUTER_API_KEY="")
    def test_a_missing_key_fails_to_connect(self) -> None:
        with self.assertRaises(SessionConnectError) as caught:
            self.run_turns(OpenRouterSession(make_transcript(), rate_limits=NoLimits()), "one")
        self.assertEqual(caught.exception.reason, "openrouter_unconfigured")


def models_response(*ids: str) -> httpx.Response:
    return httpx.Response(200, json={"data": [{"id": i} for i in ids]}, request=httpx.Request("GET", "https://openrouter.test/models"))


@override_settings(OPENROUTER_API_KEY="test-key", OPENROUTER_BASE_URL="https://openrouter.test/api/v1")
class OpenRouterTargetApiTests(TestCase):
    def setUp(self) -> None:
        _, key = APIKey.objects.create_key(name="tests")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")

    def create(self, options, name="or-1"):
        with patch(MODELS_URL, return_value=models_response(MODEL)) as get:
            resp = self.client.post(
                "/api/targets",
                data=json.dumps({"name": name, "interface": "openrouter", "options": options}),
                content_type="application/json",
            )
        return resp, get

    def test_a_target_is_ready_and_shows_its_default_prompt(self) -> None:
        resp, get = self.create({"model": MODEL})
        self.assertEqual(resp.status_code, 201, resp.content)
        body = resp.json()
        self.assertEqual((body["status"], body["url"]), ("ready", "https://openrouter.test/api/v1"))
        self.assertEqual(
            body["details"], {"model": MODEL, "system_prompt": DEFAULT_SYSTEM_PROMPT, "temperature": None, "max_tokens": None}
        )
        self.assertEqual(get.call_args.args[0], "https://openrouter.test/api/v1/models")
        detail = self.client.get(f"/api/targets/{body['target_id']}").json()
        self.assertEqual(detail["details"]["system_prompt"], DEFAULT_SYSTEM_PROMPT)

    def test_a_custom_prompt_and_knobs_are_stored(self) -> None:
        resp, _ = self.create({"model": MODEL, "system_prompt": "Be brief.", "temperature": 0.2, "max_tokens": 300})
        self.assertEqual(resp.status_code, 201, resp.content)
        advisor = OpenRouterAdvisor.objects.get(target__name="or-1")
        self.assertEqual((advisor.system_prompt, advisor.temperature, advisor.max_tokens), ("Be brief.", 0.2, 300))

    def test_bad_options_are_a_400_and_create_nothing(self) -> None:
        for options in ({}, {"model": ""}, {"model": MODEL, "temperature": 3}, {"model": MODEL, "max_tokens": 0}, {"model": MODEL, "extra": 1}):
            with self.subTest(options=options):
                resp, _ = self.create(options)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn("Invalid options for openrouter", resp.json()["detail"])
        self.assertFalse(Target.objects.exists())

    def test_an_unknown_model_is_a_400(self) -> None:
        resp, _ = self.create({"model": "vendor/typo"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("does not serve", resp.json()["detail"])
        self.assertFalse(Target.objects.exists())

    def test_an_unreachable_model_list_is_a_400(self) -> None:
        with patch(MODELS_URL, side_effect=httpx.ConnectError("down")):
            resp = self.client.post(
                "/api/targets",
                data=json.dumps({"name": "or-1", "interface": "openrouter", "options": {"model": MODEL}}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Could not check", resp.json()["detail"])

    @override_settings(OPENROUTER_API_KEY="")
    def test_a_missing_key_is_a_400(self) -> None:
        resp, get = self.create({"model": MODEL})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("OPENROUTER_API_KEY", resp.json()["detail"])
        get.assert_not_called()

    def test_jobs_take_no_target_options(self) -> None:
        resp, _ = self.create({"model": MODEL})
        resp = self.client.post(
            "/api/generate-synthetic-data",
            data=json.dumps({"job_name": "j", "persona_ids": [], "goal_ids": [], "target_id": resp.json()["target_id"], "target_options": {"model": "x"}}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)


class OpenRouterConversationTests(TestCase):
    def test_a_conversation_completes_and_costs_what_openrouter_reported(self) -> None:
        transcript = make_transcript()
        client = FakeClient(completion("What kind of job?", cost=0.001), completion("Good luck.", cost=0.002))
        runner = ConversationRunner(
            transcript, llm_client=FakePersonaLLM(), session_kwargs={"client": client, "rate_limits": NoLimits()}
        )
        runner.llm_client.end_token = runner.persona.end_token

        async_to_sync(runner.run)()

        transcript.refresh_from_db()
        self.assertEqual(transcript.status, TranscriptStatus.COMPLETED)
        advisor = Message.objects.filter(transcript=transcript, type=MessageRole.ADVISOR).order_by("sequence_number")
        self.assertEqual([m.text_content for m in advisor], ["What kind of job?", "Good luck."])
        self.assertAlmostEqual(float(transcript.total_cost), 0.003)
        self.assertEqual(client.closed, 1)
