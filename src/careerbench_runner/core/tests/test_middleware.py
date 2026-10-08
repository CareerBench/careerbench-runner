"""/healthz answers before host validation; everything else stays strict."""
from __future__ import annotations

from django.test import Client, SimpleTestCase, override_settings


@override_settings(ALLOWED_HOSTS=["api.example.test"])
class HealthCheckMiddlewareTests(SimpleTestCase):
    def test_healthz_ignores_host_header(self) -> None:
        resp = Client().get("/healthz", HTTP_HOST="10.0.1.23")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"ok": True})

    def test_other_paths_still_validate_host(self) -> None:
        resp = Client(raise_request_exception=False).get("/api/docs", HTTP_HOST="10.0.1.23")
        self.assertEqual(resp.status_code, 400)
