"""Tests for advisor targets and per-job target selection."""
from __future__ import annotations

import json
import uuid
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from rest_framework_api_key.models import APIKey

from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.jobs.models import SyntheticJob, Transcript
from careerbench_runner.content.models import GoalDefinition, Persona
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.interfaces.echo.interface import DEFAULT_TARGET_NAME, DEFAULT_TARGET_URL, EchoInterface
from careerbench_runner.targets.services import NoDefaultTarget, TargetNotFound, TargetService
from careerbench_runner.targets.testing import temporary_interface


class ApiClientMixin:
    def setUp(self) -> None:
        super().setUp()
        _, key = APIKey.objects.create_key(name="tests")
        self.client = Client(HTTP_AUTHORIZATION=f"Api-Key {key}")

    def post_json(self, path: str, payload: dict):
        return self.client.post(
            path, data=json.dumps(payload), content_type="application/json"
        )


class DefaultTargetTests(TestCase):
    def test_default_is_created_from_the_default_interface_once(self) -> None:
        first = TargetService().default()
        second = TargetService().default()
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(first.name, DEFAULT_TARGET_NAME)
        self.assertEqual(first.interface, EchoInterface.key)
        self.assertEqual(first.url, DEFAULT_TARGET_URL)
        self.assertEqual(first.status, TargetStatus.READY)
        self.assertEqual(Target.objects.filter(name=DEFAULT_TARGET_NAME).count(), 1)

    def test_a_same_named_target_of_another_interface_is_not_the_default(self) -> None:
        Target.objects.create(name=DEFAULT_TARGET_NAME, interface="other", url="https://other.test")
        with self.assertRaisesMessage(NoDefaultTarget, "'other'"):
            TargetService().default()

    def test_resolve_none_returns_default(self) -> None:
        self.assertEqual(TargetService().resolve(None).name, DEFAULT_TARGET_NAME)

    def test_resolve_unknown_raises(self) -> None:
        with self.assertRaises(TargetNotFound):
            TargetService().resolve(uuid.uuid4())


class TargetApiTests(ApiClientMixin, TestCase):
    def test_list_includes_default(self) -> None:
        resp = self.client.get("/api/targets")
        self.assertEqual(resp.status_code, 200)
        names = [t["name"] for t in resp.json()]
        self.assertIn(TargetService().default().name, names)

    def test_unauthenticated_is_rejected(self) -> None:
        resp = Client().get("/api/targets")
        self.assertEqual(resp.status_code, 401)

    def test_create_static_and_get(self) -> None:
        resp = self.post_json(
            "/api/targets",
            {"name": "local", "interface": "echo", "url": "http://localhost:8000/"},
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        body = resp.json()
        self.assertEqual(body["url"], "http://localhost:8000")
        self.assertIsNone(body["details"])
        self.assertEqual(body["status"], "ready")

        got = self.client.get(f"/api/targets/{body['target_id']}")
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.json()["name"], "local")

    def test_duplicate_name_is_400(self) -> None:
        payload = {"name": "dup", "interface": "echo", "url": "http://a.test"}
        self.assertEqual(self.post_json("/api/targets", payload).status_code, 201)
        self.assertEqual(self.post_json("/api/targets", payload).status_code, 400)

    def test_unknown_target_is_404(self) -> None:
        resp = self.client.get(f"/api/targets/{uuid.uuid4()}")
        self.assertEqual(resp.status_code, 404)


class JobSubmissionTargetTests(ApiClientMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.persona = Persona.objects.create(
            user_persona="A learner.", slug="learner"
        )
        self.goal = GoalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="explore",
            name="Explore",
            body="Explore careers.",
            external_refs={"external_id": str(uuid.uuid4())},
            content_hash="hash",
        )
        self.payload = {"job_name": "job", "persona_ids": [], "goal_ids": []}

    def _submit(self, extra: dict | None = None):
        with patch("careerbench_runner.jobs.tasks.run_transcript") as task:
            resp = self.post_json(
                "/api/generate-synthetic-data", {**self.payload, **(extra or {})}
            )
        return resp, task

    def test_omitted_target_uses_default(self) -> None:
        resp, task = self._submit()
        self.assertEqual(resp.status_code, 202, resp.content)
        default = TargetService().default()
        self.assertEqual(resp.json()["target"]["target_id"], str(default.uuid))
        job = SyntheticJob.objects.get(uuid=resp.json()["synthetic_job_id"])
        self.assertEqual(job.target_id, default.pk)
        task.apply_async.assert_called_once()
        self.assertEqual(task.apply_async.call_args.kwargs["queue"], "gen")

    def test_explicit_target_is_used_and_returned_on_retrieve(self) -> None:
        target = Target.objects.create(
            name="other", interface="echo", url="https://other.test"
        )
        resp, _ = self._submit({"target_id": str(target.uuid)})
        self.assertEqual(resp.status_code, 202, resp.content)
        job_id = resp.json()["synthetic_job_id"]
        self.assertEqual(SyntheticJob.objects.get(uuid=job_id).target_id, target.pk)

        got = self.client.get(f"/api/retrieve-synthetic-data?synthetic_job_id={job_id}")
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.json()["target"]["url"], "https://other.test")

    def test_unknown_target_is_404(self) -> None:
        resp, task = self._submit({"target_id": str(uuid.uuid4())})
        self.assertEqual(resp.status_code, 404)
        task.apply_async.assert_not_called()

    def test_an_interface_with_its_own_queue_routes_there(self) -> None:
        class SlowEcho(EchoInterface):
            key = "slow"
            queue = "gen.slow"
            is_default = False

        with temporary_interface(SlowEcho):
            target = Target.objects.create(name="slow", interface="slow", url="http://slow.test/")
            resp, task = self._submit({"target_id": str(target.uuid)})
        self.assertEqual(resp.status_code, 202, resp.content)
        self.assertEqual(task.apply_async.call_args.kwargs["queue"], "gen.slow")

    def test_not_ready_target_is_rejected(self) -> None:
        target = Target.objects.create(
            name="pending",
            interface="echo",
            url="https://pending.test",
            status=TargetStatus.PROVISIONING,
        )
        resp, task = self._submit({"target_id": str(target.uuid)})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("not ready", resp.json()["detail"])
        task.apply_async.assert_not_called()
