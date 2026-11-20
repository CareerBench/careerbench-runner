"""The reference interface exercises every hook the core offers, end to end.

Creation, listing, job submission, the conversation, the persona prompt and
teardown all go through the registry; the core never learns what "echo" means.
"""
from __future__ import annotations

import json
import uuid
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.test import Client, TestCase
from rest_framework_api_key.models import APIKey

from careerbench_runner.content.models import GoalDefinition, Persona
from careerbench_runner.conversation.runner import ConversationRunner
from careerbench_runner.jobs import queues
from careerbench_runner.jobs.enums import MessageRole, TranscriptStatus
from careerbench_runner.jobs.models import Message, SyntheticJob, Transcript
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.interfaces.echo.interface import EchoInterface
from careerbench_runner.targets.interfaces.echo.session import EchoSession
from careerbench_runner.targets.registry import registry
from careerbench_runner.targets.services import NoDefaultTarget, TargetService

ECHO_ADDENDUM = EchoInterface().persona_prompt_addendum()


class SilentInterface(EchoInterface):
    """An echo that is not the default: what a deployment with no default looks like."""

    key = "silent"
    is_default = False


class RecordingPersonaLLM:
    provider = "fake"

    def __init__(self, end_token: str) -> None:
        self.end_token = end_token
        self.prompts: list[str] = []

    async def generate_completion(self, prompt, model, temperature, cache_block_ends=None):
        from careerbench_runner.llm.usage import LLMUsage

        self.prompts.append(prompt)
        if len(self.prompts) == 1:
            return "hello advisor", LLMUsage()
        return f"bye {self.end_token}", LLMUsage()

    async def aclose(self) -> None:
        return None


class EchoInterfaceTests(TestCase):
    def setUp(self) -> None:
        _, key = APIKey.objects.create_key(name="tests")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")
        self.persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        # No external refs: an interface that needs none must accept it.
        self.goal = GoalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="explore", name="Explore", body="Explore.", content_hash="h"
        )

    def post_json(self, path, payload):
        return self.client.post(path, data=json.dumps(payload), content_type="application/json")

    def test_registration_creation_jobs_and_teardown_go_through_the_hooks(self) -> None:
        listed = {i["key"]: i for i in self.client.get("/api/targets/interfaces").json()}
        self.assertEqual(listed["echo"]["description"], EchoInterface().description)
        self.assertTrue(listed["echo"]["is_default"])

        resp = self.post_json("/api/targets", {"name": "echo-1", "interface": "echo", "url": "http://echo.test/"})
        self.assertEqual(resp.status_code, 201, resp.content)
        body = resp.json()
        self.assertEqual((body["status"], body["url"], body["details"]), ("ready", "http://echo.test", None))
        target_id = body["target_id"]

        resp = self.post_json("/api/targets", {"name": "echo-2", "interface": "echo", "options": {"provisioner": "docker"}})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("take no options", resp.json()["detail"])

        with patch("careerbench_runner.jobs.tasks.run_transcript") as task:
            resp = self.post_json(
                "/api/generate-synthetic-data",
                {"job_name": "j", "persona_ids": [], "goal_ids": [], "target_id": target_id, "target_options": {"prefix": "Well. "}},
            )
        self.assertEqual(resp.status_code, 202, resp.content)
        self.assertEqual(resp.json()["target_options"], {"prefix": "Well. "})
        self.assertEqual(task.apply_async.call_args.kwargs["queue"], queues.GEN)

        resp = self.post_json(
            "/api/generate-synthetic-data",
            {"job_name": "k", "persona_ids": [], "goal_ids": [], "target_id": target_id, "target_options": {"model": "x"}},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("only `prefix`", resp.json()["detail"])

        resp = self.client.delete(f"/api/targets/{target_id}?force=true")
        self.assertEqual(resp.status_code, 202, resp.content)
        self.assertEqual(Target.objects.get(uuid=target_id).status, TargetStatus.TORN_DOWN)

    def test_the_runner_uses_the_session_and_the_prompt_addendum(self) -> None:
        target = Target.objects.create(name="echo", interface="echo", url="http://echo.test")
        job = SyntheticJob.objects.create(name="j", target=target, target_options={"prefix": "Well. "})
        transcript = Transcript.objects.create(parent_job=job, persona=self.persona, goal=self.goal)
        runner = ConversationRunner(transcript, llm_client=RecordingPersonaLLM(""))
        llm = runner.llm_client
        llm.end_token = runner.persona.end_token
        self.assertIsInstance(runner.session, EchoSession)

        async_to_sync(runner.run)()

        transcript.refresh_from_db()
        self.assertEqual(transcript.status, TranscriptStatus.COMPLETED)
        self.assertIn("echo_session", transcript.session_ref)
        advisor = list(Message.objects.filter(transcript=transcript, type=MessageRole.ADVISOR).order_by("sequence_number"))
        self.assertEqual(advisor[0].text_content, "Well. You said: hello advisor")
        self.assertTrue(all(ECHO_ADDENDUM in prompt for prompt in llm.prompts))
        self.assertNotIn("chiplist", llm.prompts[0])


class NoDefaultTargetTests(TestCase):
    """A deployment whose interfaces set no default has no default target: jobs must name one."""

    def setUp(self) -> None:
        _, key = APIKey.objects.create_key(name="tests")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")
        Persona.objects.create(user_persona="A learner.", slug="learner")
        # Whatever this deployment registered, pretend none of it sets a default.
        self._saved = dict(registry._interfaces)
        registry._interfaces.clear()
        registry.register(SilentInterface)

    def tearDown(self) -> None:
        registry._interfaces.clear()
        registry._interfaces.update(self._saved)

    def test_no_default_is_a_clear_400_and_listing_still_works(self) -> None:
        self.assertIsNone(registry.default())
        with self.assertRaises(NoDefaultTarget):
            TargetService().default()
        resp = self.client.post(
            "/api/generate-synthetic-data",
            data=json.dumps({"job_name": "j", "persona_ids": [], "goal_ids": []}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("pass target_id", resp.json()["detail"])
        listed = self.client.get("/api/targets")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json(), [])
