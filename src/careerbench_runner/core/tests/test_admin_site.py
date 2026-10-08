"""The back office: every changelist renders, every admin asset exists.

The production image serves statics through a manifest, so a stylesheet a
ModelAdmin's Media names but nobody ships is a 500 on that changelist and
nowhere else. Locally the plain storage lets it slide, which is how one went
missing in a refactor. These tests fail either way.
"""
from __future__ import annotations

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.test import Client, TestCase
from django.urls import reverse

from careerbench_runner.core.admin import CompactAdminMixin


class AdminSiteTests(TestCase):
    def setUp(self) -> None:
        self.client = Client()
        self.client.force_login(get_user_model().objects.create_superuser("root@example.com", password="pw"))

    def test_every_admin_media_file_is_shipped(self) -> None:
        missing = []
        for model_admin in admin.site._registry.values():
            media = model_admin.media
            paths = list(media._js) + [p for medium in media._css.values() for p in medium]
            for path in paths:
                if path.startswith(("http://", "https://", "//")):
                    continue
                if finders.find(path) is None:
                    missing.append((model_admin.__class__.__name__, path))
        self.assertEqual(missing, [])

    def test_every_changelist_renders(self) -> None:
        for model, model_admin in admin.site._registry.items():
            url = reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist")
            with self.subTest(model=model._meta.label):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200, model._meta.label)
                if isinstance(model_admin, CompactAdminMixin) and model_admin.search_fields:
                    self.assertContains(resp, "Searchable fields are:", msg_prefix=model._meta.label)

    def test_index_and_headers(self) -> None:
        resp = self.client.get(reverse("admin:index"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, admin.site.site_header)

    def test_target_admin_explains_interfaces_from_the_registry(self) -> None:
        add_form = self.client.get(reverse("admin:targets_target_add"))
        self.assertEqual(add_form.status_code, 200)
        self.assertContains(add_form, '<option value="echo"')
        self.assertContains(add_form, "Registered in this deployment")
        # The description is each interface's own docstring.
        self.assertContains(add_form, "Replies with the learner")
        self.assertContains(add_form, "the default: jobs without a target_id")
        self.assertContains(add_form, "Only these values are accepted")

        changelist = self.client.get(reverse("admin:targets_target_changelist"))
        self.assertContains(changelist, "which interfaces this deployment runs")
        self.assertContains(changelist, "Create <b>provisioned</b> targets through the API")
