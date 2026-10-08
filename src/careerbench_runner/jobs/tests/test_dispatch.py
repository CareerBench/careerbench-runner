"""Queue routing for generation dispatch and 429 bodies."""
from __future__ import annotations

import json
import uuid
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from rest_framework_api_key.models import APIKey

from careerbench_runner.jobs import queues
from careerbench_runner.jobs.enums import TranscriptStatus
from careerbench_runner.jobs.models import SyntheticJob, Transcript
from careerbench_runner.jobs.services import JobDispatcher
from careerbench_runner.content.models import GoalDefinition, Persona
from careerbench_runner.targets.interfaces.echo.interface import EchoInterface
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.testing import temporary_interface


class SlowEcho(EchoInterface):
    key = "slow"
    queue = "gen.slow"
    is_default = False


class DispatcherQueueTests(TestCase):
    def setUp(self) -> None:
        self.persona = Persona.objects.create(user_persona="A learner.", slug="learner")

    def _job_with_transcripts(self, kind: str) -> list[Transcript]:
        target = Target.objects.create(name=f"t-{kind}", interface=kind, url="https://x.test")
        job = SyntheticJob.objects.create(name="job", target=target)
        return [
            Transcript.objects.create(
                parent_job=job, persona=self.persona
            )
            for _ in range(2)
        ]

    def test_the_default_interface_routes_to_gen(self) -> None:
        transcripts = self._job_with_transcripts("echo")
        with patch("careerbench_runner.jobs.tasks.run_transcript") as task:
            JobDispatcher().dispatch(transcripts)
        self.assertEqual(task.apply_async.call_count, 2)
        for call in task.apply_async.call_args_list:
            self.assertEqual(call.kwargs["queue"], queues.GEN)

    def test_an_interface_with_its_own_queue_routes_there(self) -> None:
        with temporary_interface(SlowEcho):
            transcripts = self._job_with_transcripts("slow")
            with patch("careerbench_runner.jobs.tasks.run_transcript") as task:
                JobDispatcher().dispatch(transcripts)
        for call in task.apply_async.call_args_list:
            self.assertEqual(call.kwargs["queue"], "gen.slow")

    def test_empty_dispatch_is_noop(self) -> None:
        with patch("careerbench_runner.jobs.tasks.run_transcript") as task:
            JobDispatcher().dispatch([])
        task.apply_async.assert_not_called()


@override_settings(MAX_CONCURRENT_GEN=1)
class SubmitGateByQueueTests(TestCase):
    def setUp(self) -> None:
        _, key = APIKey.objects.create_key(name="tests")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")
        self.persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        GoalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="explore",
            name="Explore",
            body="Explore.",
            external_refs={"external_id": str(uuid.uuid4())},
            content_hash="h",
        )

    def _submit(self) -> tuple[int, dict]:
        with patch("careerbench_runner.jobs.tasks.run_transcript"):
            resp = self.client.post(
                "/api/generate-synthetic-data",
                data=json.dumps({"job_name": "j", "persona_ids": [], "goal_ids": []}),
                content_type="application/json",
            )
        return resp.status_code, resp.json()

    def test_second_submit_gets_429_naming_the_queue(self) -> None:
        status, _ = self._submit()
        self.assertEqual(status, 202)
        status, body = self._submit()
        self.assertEqual(status, 429)
        self.assertEqual(body["queue"], queues.GEN)
        self.assertEqual(body["max_concurrent_tasks"], 1)

    def test_eval_queue_is_not_blocked_by_generation(self) -> None:
        status, _ = self._submit()
        self.assertEqual(status, 202)
        # A saturated gen queue must not 429 an eval submission on its own
        # gate; this payload fails validation instead (no completed transcripts).
        resp = self.client.post(
            "/api/evaluate-job",
            data=json.dumps(
                {
                    "eval_run_name": "r",
                    "synthetic_job_id": str(SyntheticJob.objects.get().uuid),
                    "eval_ids": [],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400, resp.content)
