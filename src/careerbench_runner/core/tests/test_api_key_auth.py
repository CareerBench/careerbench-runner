"""Full-access vs read-only API keys."""
from __future__ import annotations

import json
import uuid
from io import StringIO

from django.core.management import call_command
from django.test import Client, TestCase
from rest_framework_api_key.models import APIKey

from careerbench_runner.core.models import ReadOnlyAPIKey
from careerbench_runner.targets.models import Target

TARGET = {"name": "echo-1", "interface": "echo", "url": "http://echo.test/"}


def _client(key: str) -> Client:
    return Client(HTTP_AUTHORIZATION=f"Api-Key {key}")


class ApiKeyAuthTests(TestCase):
    def setUp(self) -> None:
        _, self.full_key = APIKey.objects.create_key(name="full")
        self.ro_record, self.ro_key = ReadOnlyAPIKey.objects.create_key(name="ro")

    def test_read_only_key_can_read(self) -> None:
        self.assertEqual(_client(self.ro_key).get("/api/synthetic-jobs").status_code, 200)

    def test_read_only_key_cannot_write(self) -> None:
        client = _client(self.ro_key)
        resp = client.post("/api/targets", json.dumps(TARGET), content_type="application/json")
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(Target.objects.filter(name="echo-1").exists())
        self.assertEqual(client.delete(f"/api/targets/{uuid.uuid4()}").status_code, 403)

    def test_full_key_can_write(self) -> None:
        resp = _client(self.full_key).post(
            "/api/targets", json.dumps(TARGET), content_type="application/json"
        )
        self.assertEqual(resp.status_code, 201, resp.content)

    def test_revoked_read_only_key_is_rejected(self) -> None:
        self.ro_record.revoked = True
        self.ro_record.save()
        self.assertEqual(_client(self.ro_key).get("/api/synthetic-jobs").status_code, 401)

    def test_command_creates_a_read_only_key(self) -> None:
        out = StringIO()
        call_command("create_api_key", "cli", "--read-only", stdout=out)
        self.assertIn("read-only API key 'cli'", out.getvalue())
        self.assertTrue(ReadOnlyAPIKey.objects.filter(name="cli").exists())
        self.assertFalse(APIKey.objects.filter(name="cli").exists())

    def test_command_prints_an_export_line_that_authenticates(self) -> None:
        out = StringIO()
        call_command("create_api_key", "shell", stdout=out)
        export_lines = [line for line in out.getvalue().splitlines() if line.startswith("export RUNNER_API_KEY=")]
        self.assertEqual(len(export_lines), 1)
        key = export_lines[0].removeprefix("export RUNNER_API_KEY=").strip("'")
        self.assertEqual(_client(key).get("/api/synthetic-jobs").status_code, 200)
