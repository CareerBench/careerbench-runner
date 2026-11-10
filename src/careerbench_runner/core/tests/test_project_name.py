"""PROJECT_NAME names the deployment everywhere a person sees a title."""
from __future__ import annotations

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from careerbench_runner.api import api
from careerbench_runner.core.context_processors import project


class ProjectNameTests(TestCase):
    def setUp(self) -> None:
        self.client = Client()
        self.client.force_login(get_user_model().objects.create_user("staff@example.com", password="pw", is_staff=True))

    def test_default_is_the_runner(self) -> None:
        self.assertEqual(settings.PROJECT_NAME, "CareerBench Runner")

    def test_context_processor_exposes_the_name(self) -> None:
        with override_settings(PROJECT_NAME="Acme Bench"):
            self.assertEqual(project(None), {"project_name": "Acme Bench", "explorer_name": "CareerBench Explorer"})

    def test_api_title_and_admin_headers_follow_the_setting(self) -> None:
        # Both are fixed at import / app-ready time, so they mirror the configured value.
        self.assertEqual(api.title, settings.PROJECT_NAME)
        self.assertEqual(admin.site.site_header, f"{settings.PROJECT_NAME} admin")
        self.assertEqual(admin.site.site_title, settings.PROJECT_NAME)

    @override_settings(PROJECT_NAME="Acme Bench", EXPLORER_NAME="Acme Explorer")
    def test_docs_and_explorer_pages_render_the_name(self) -> None:
        docs = self.client.get(reverse("docs:index"))
        self.assertEqual(docs.status_code, 200)
        self.assertContains(docs, "<title>What CareerBench Runner is · Acme Bench docs</title>")
        self.assertContains(docs, "Acme Bench <span>docs</span>")

        explorer = self.client.get(reverse("explorer:runs_list"))
        self.assertEqual(explorer.status_code, 200)
        self.assertContains(explorer, "<title>Evaluation runs &middot; Acme Explorer</title>")
        self.assertNotContains(explorer, "Synthetic Eval Explorer")
