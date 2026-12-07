"""First-run setup and the Settings page: admin account, provider keys, runner API keys, Load content."""
from __future__ import annotations

import copy
import subprocess
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

from celery.signals import task_prerun
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from rest_framework_api_key.models import APIKey

from careerbench_runner.conf import PUBLISHABLE_TOOL_SERVERS
from careerbench_runner.content.models import ContentSnapshot
from careerbench_runner.core.local_login import LOCAL_ADMIN_EMAIL
from careerbench_runner.core.models import ProviderKey, ReadOnlyAPIKey, ToolServerBinding
from careerbench_runner.core.provider_keys import applied_keys, applied_tool_servers
from careerbench_runner.explorer.tests.test_explorer import _TEST_STORAGES


@override_settings(STORAGES=_TEST_STORAGES)
class FirstRunSetupTests(TestCase):
    def test_a_fresh_install_sends_the_login_page_to_setup(self) -> None:
        response = self.client.get("/admin/login/")
        self.assertRedirects(response, "/setup/", fetch_redirect_response=False)

    def test_setup_creates_the_admin_and_signs_them_in(self) -> None:
        response = self.client.post(
            "/setup/", {"email": "Me@Example.com", "password": "long-enough", "password_again": "long-enough"}
        )
        self.assertRedirects(response, "/settings/", fetch_redirect_response=False)
        admin = get_user_model().objects.get()
        self.assertEqual(admin.email, "me@example.com")
        self.assertTrue(admin.is_superuser)
        self.assertTrue(admin.check_password("long-enough"))
        self.assertEqual(self.client.get("/settings/").status_code, 200)

    def test_mismatched_passwords_create_nothing(self) -> None:
        response = self.client.post(
            "/setup/", {"email": "me@example.com", "password": "long-enough", "password_again": "different"}
        )
        self.assertContains(response, "The two passwords don&#x27;t match.")
        self.assertFalse(get_user_model().objects.exists())

    def test_setup_is_gone_once_an_admin_exists(self) -> None:
        get_user_model().objects.create_superuser(email="first@example.com", password="pw-pw-pw-pw")
        response = self.client.post(
            "/setup/", {"email": "second@example.com", "password": "long-enough", "password_again": "long-enough"}
        )
        self.assertRedirects(response, "/settings/", fetch_redirect_response=False)
        self.assertFalse(get_user_model().objects.filter(email="second@example.com").exists())
        self.assertEqual(self.client.get("/admin/login/").status_code, 200)

    def test_the_setup_page_is_a_card_without_the_nav(self) -> None:
        response = self.client.get("/setup/")
        self.assertTemplateUsed(response, "explorer/auth_base.html")
        self.assertContains(response, "Create your admin account")
        self.assertNotContains(response, 'aria-label="Primary"')

    def test_the_login_page_uses_the_runners_sign_in_card(self) -> None:
        get_user_model().objects.create_superuser(email="first@example.com", password="pw-pw-pw-pw")
        response = self.client.get("/admin/login/?next=/jobs/new/")
        self.assertTemplateUsed(response, "explorer/login.html")
        self.assertContains(response, '<input type="hidden" name="next" value="/jobs/new/">', html=True)

    def test_signing_in_returns_to_the_page_asked_for(self) -> None:
        get_user_model().objects.create_superuser(email="first@example.com", password="pw-pw-pw-pw")
        response = self.client.post(
            "/admin/login/?next=/jobs/new/", {"username": "first@example.com", "password": "pw-pw-pw-pw", "next": "/jobs/new/"}
        )
        self.assertRedirects(response, "/jobs/new/", fetch_redirect_response=False)

    def test_a_wrong_password_is_shown_on_the_card(self) -> None:
        get_user_model().objects.create_superuser(email="first@example.com", password="pw-pw-pw-pw")
        response = self.client.post("/admin/login/", {"username": "first@example.com", "password": "nope"})
        self.assertTemplateUsed(response, "explorer/login.html")
        self.assertContains(response, 'role="alert"')


@override_settings(
    STORAGES=_TEST_STORAGES,
    DEBUG=True,
    LOCAL_NO_LOGIN=True,
    BIND_HOST="127.0.0.1",
    ALLOWED_HOSTS=["localhost", "127.0.0.1", "abc.ngrok.app"],
)
class NoLoginModeTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = Client(HTTP_HOST="localhost:1080")

    def assertSentToLogin(self, response) -> None:
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])

    def test_a_fresh_install_goes_straight_to_settings(self) -> None:
        response = self.client.get("/settings/")
        self.assertContains(response, "No login needed on this machine.")
        local_admin = get_user_model().objects.get()
        self.assertEqual(local_admin.email, LOCAL_ADMIN_EMAIL)
        self.assertTrue(local_admin.is_superuser)
        self.assertFalse(local_admin.has_usable_password())

    def test_setup_and_the_login_page_are_skipped(self) -> None:
        self.assertRedirects(self.client.get("/setup/"), "/settings/", fetch_redirect_response=False)
        self.assertRedirects(self.client.get("/admin/login/"), "/admin/", fetch_redirect_response=False)
        self.assertEqual(self.client.get("/admin/").status_code, 200)

    def test_a_loopback_ip_works_like_localhost(self) -> None:
        for host in ("127.0.0.1:1080", "[::1]:1080"):
            with self.subTest(host=host), self.settings(ALLOWED_HOSTS=["127.0.0.1", "[::1]"]):
                self.assertEqual(Client(HTTP_HOST=host).get("/settings/").status_code, 200)

    def test_a_tunnel_still_gets_the_setup_page(self) -> None:
        tunnel = Client(HTTP_HOST="abc.ngrok.app")
        self.assertSentToLogin(tunnel.get("/settings/"))
        self.assertRedirects(tunnel.get("/admin/login/"), "/setup/", fetch_redirect_response=False)
        self.assertFalse(get_user_model().objects.exists())

    def test_it_is_off_when_any_condition_fails(self) -> None:
        conditions = {
            "production or the test runner": {"DEBUG": False},
            "turned off in .env": {"LOCAL_NO_LOGIN": False},
            "ports open to the network": {"BIND_HOST": "0.0.0.0"},
        }
        for reason, overrides in conditions.items():
            with self.subTest(reason), self.settings(**overrides):
                self.assertSentToLogin(self.client.get("/settings/"))

    def test_turning_it_off_brings_back_the_setup_page(self) -> None:
        self.client.get("/settings/")
        with self.settings(LOCAL_NO_LOGIN=False):
            self.assertSentToLogin(self.client.get("/settings/"))
            self.assertRedirects(self.client.get("/admin/login/"), "/setup/", fetch_redirect_response=False)

    def test_a_deactivated_local_admin_is_not_signed_in(self) -> None:
        self.client.get("/settings/")
        get_user_model().objects.filter(email=LOCAL_ADMIN_EMAIL).update(is_active=False)
        self.assertSentToLogin(self.client.get("/settings/"))

    def test_a_password_login_is_kept(self) -> None:
        get_user_model().objects.create_superuser(email="me@example.com", password="pw-pw-pw-pw")
        self.client.login(email="me@example.com", password="pw-pw-pw-pw")
        response = self.client.get("/settings/")
        self.assertEqual(response.wsgi_request.user.email, "me@example.com")
        self.assertFalse(get_user_model().objects.filter(email=LOCAL_ADMIN_EMAIL).exists())

    def test_the_api_still_needs_a_key(self) -> None:
        self.assertEqual(self.client.get("/api/targets").status_code, 401)


class AdminClientMixin:
    def setUp(self) -> None:
        super().setUp()
        self.admin = get_user_model().objects.create_superuser(email="admin@example.com", password="pw-pw-pw-pw")
        self.client = Client()
        self.client.force_login(self.admin)


@override_settings(STORAGES=_TEST_STORAGES)
class SettingsAccessTests(TestCase):
    def test_staff_who_are_not_admins_are_sent_to_the_login(self) -> None:
        get_user_model().objects.create_superuser(email="admin@example.com", password="pw-pw-pw-pw")
        staff = get_user_model().objects.create_user(email="staff@example.com", password="pw", is_staff=True)
        self.client.force_login(staff)
        response = self.client.get("/settings/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])


@override_settings(STORAGES=_TEST_STORAGES)
class ProviderKeyTests(AdminClientMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        # Saved keys are copied into settings for the whole process. A per-test override
        # throws those copies away after each test, and nothing starts out copied.
        self.enterContext(
            override_settings(ANTHROPIC_API_KEY="key-from-env-file", OPENROUTER_API_KEY="", OPENAI_API_KEY="")
        )
        applied_keys.clear()
        self.addCleanup(applied_keys.clear)

    def save(self, provider: str, value: str):
        return self.client.post("/settings/", {"action": "save_provider_key", "provider": provider, "value": value})

    def test_the_page_is_numbered_onboarding_steps(self) -> None:
        response = self.client.get("/settings/")
        headings = (
            "1 &middot; Bench content",
            "2 &middot; Provider keys",
            "3 &middot; Tool servers",
            "4 &middot; Runner API keys",
        )
        for heading in headings:
            with self.subTest(heading=heading):
                self.assertContains(response, heading)
        self.assertContains(response, "Not loaded yet")
        self.assertContains(response, "Next: create a target")

    def test_a_saved_key_shows_only_its_last_four_characters(self) -> None:
        self.save("anthropic", "sk-ant-secret-1234")
        response = self.client.get("/settings/")
        self.assertContains(response, "&hellip;1234")
        self.assertContains(response, "from the settings page")
        self.assertNotContains(response, "sk-ant-secret-1234")

    def test_a_saved_key_replaces_the_env_key_from_the_next_request(self) -> None:
        self.save("anthropic", "sk-ant-saved")
        self.client.get("/settings/")
        self.assertEqual(settings.ANTHROPIC_API_KEY, "sk-ant-saved")

    def test_removing_it_falls_back_to_the_env_file(self) -> None:
        self.save("anthropic", "sk-ant-saved")
        self.client.post("/settings/", {"action": "remove_provider_key", "provider": "anthropic"})
        self.client.get("/settings/")
        self.assertFalse(ProviderKey.objects.exists())
        self.assertEqual(settings.ANTHROPIC_API_KEY, settings.CAREERBENCH.providers.anthropic_api_key)

    def test_workers_pick_up_a_saved_key_when_a_task_starts(self) -> None:
        ProviderKey.objects.create(provider="openrouter", value="sk-or-saved")
        task_prerun.send(sender=None, task_id="t", task=None)
        self.assertEqual(settings.OPENROUTER_API_KEY, "sk-or-saved")

    def test_nothing_saved_leaves_the_setting_alone(self) -> None:
        self.client.get("/settings/")
        self.assertEqual(settings.ANTHROPIC_API_KEY, "key-from-env-file")
        # The page reads .env keys from settings.CAREERBENCH, which override_settings doesn't
        # reach, so stand in an .env key here rather than depend on the machine's own .env.
        env_keys = {"anthropic": "key-from-env-file"}
        with patch("careerbench_runner.core.provider_keys.env_key", lambda provider: env_keys.get(provider, "")):
            response = self.client.get("/settings/")
        self.assertContains(response, "from the .env")

    def test_an_empty_key_is_not_saved(self) -> None:
        response = self.save("anthropic", "   ")
        self.assertRedirects(response, "/settings/", fetch_redirect_response=False)
        self.assertFalse(ProviderKey.objects.exists())


@override_settings(STORAGES=_TEST_STORAGES)
class ToolServerTests(AdminClientMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        tool_servers = {
            "career_pathways": {
                "description": "O@W occupation pathways.",
                "default_url": "https://mcp.default.example.org/",
                "tools": {},
                "position": 0,
                "tool_order": [],
            }
        }
        ContentSnapshot.objects.create(commit="3f2a91c0", vocabularies={"tool_servers": tool_servers})
        self.enterContext(override_settings(JUDGE_TOOL_SERVERS={}))
        # .env bindings come from settings.CAREERBENCH, which override_settings doesn't reach,
        # so stand them in here rather than depend on the machine's own .env.
        self.env = {}
        self.enterContext(patch("careerbench_runner.core.provider_keys.env_tool_servers", lambda: self.env))
        applied_tool_servers.clear()
        self.addCleanup(applied_tool_servers.clear)

    def save(self, url: str, api_key: str):
        payload = {"action": "save_tool_server", "server": "career_pathways", "url": url, "api_key": api_key}
        return self.client.post("/settings/", payload)

    def test_a_server_the_content_names_is_listed_as_not_set(self) -> None:
        response = self.client.get("/settings/")
        self.assertContains(response, "career_pathways")
        self.assertContains(response, "O@W occupation pathways.")
        self.assertContains(response, "Not set")
        self.assertContains(response, 'value="https://mcp.default.example.org/"')
        self.assertNotIn("career_pathways", settings.JUDGE_TOOL_SERVERS)

    def test_unset_server_required_by_published_evals_shows_a_hint(self) -> None:
        from careerbench_runner.content.models import ContentStatus, EvalDefinition

        EvalDefinition.objects.create(
            content_id="11111111-1111-1111-1111-111111111111",
            slug="needs-pathways",
            name="Needs pathways",
            content_hash="hint1",
            judge_body="x",
            status=ContentStatus.PUBLISHED,
            dag={"steps": {"look": {"type": "tool", "server": "career_pathways", "tool": "lookup"}}},
        )
        response = self.client.get("/settings/")
        self.assertContains(response, "Required by 1 published eval")
        self.assertContains(response, "skipped or fail until configured")

    def test_a_saved_server_shows_its_url_and_only_the_last_four_of_its_key(self) -> None:
        self.save("https://mcp.example.org/", "oaw-secret-9876")
        response = self.client.get("/settings/")
        self.assertContains(response, "&hellip;9876")
        self.assertContains(response, "https://mcp.example.org/")
        self.assertNotContains(response, "oaw-secret-9876")

    def test_a_saved_server_is_bound_from_the_next_request(self) -> None:
        self.save("https://mcp.example.org/", "oaw-secret")
        self.client.get("/settings/")
        binding = settings.JUDGE_TOOL_SERVERS["career_pathways"]
        self.assertEqual(binding, {"url": "https://mcp.example.org/", "authorization_token": "oaw-secret"})

    def test_it_replaces_only_its_own_env_entry_and_keeps_the_env_cache_tools(self) -> None:
        self.env["career_pathways"] = {"url": "https://old.example.org/", "authorization_token": "old", "cache_tools": ["lookup_occupation"]}
        self.env["other"] = {"url": "https://other.example.org/"}
        self.save("https://mcp.example.org/", "oaw-secret")
        self.client.get("/settings/")
        bound = settings.JUDGE_TOOL_SERVERS
        self.assertEqual(bound["career_pathways"]["authorization_token"], "oaw-secret")
        self.assertEqual(bound["career_pathways"]["cache_tools"], ["lookup_occupation"])
        self.assertEqual(bound["other"], {"url": "https://other.example.org/"})

    def test_removing_it_falls_back_to_the_env_file(self) -> None:
        self.env["career_pathways"] = {"url": "https://env.example.org/", "authorization_token": "from-env"}
        self.save("https://mcp.example.org/", "oaw-secret")
        self.client.get("/settings/")
        self.client.post("/settings/", {"action": "remove_tool_server", "server": "career_pathways"})
        response = self.client.get("/settings/")
        self.assertFalse(ToolServerBinding.objects.exists())
        self.assertEqual(settings.JUDGE_TOOL_SERVERS["career_pathways"]["authorization_token"], "from-env")
        self.assertContains(response, "from the .env")

    def test_the_built_in_binding_is_labelled_as_the_default_not_the_env_file(self) -> None:
        self.env["career_pathways"] = copy.deepcopy(PUBLISHABLE_TOOL_SERVERS["career_pathways"])
        response = self.client.get("/settings/")
        self.assertContains(response, "from the built-in default")

    def test_a_different_env_binding_is_not_labelled_as_the_built_in_default(self) -> None:
        self.env["career_pathways"] = {"url": "https://env.example.org/", "authorization_token": "from-env"}
        response = self.client.get("/settings/")
        self.assertNotContains(response, "from the built-in default")
        self.assertContains(response, "&hellip;-env")

    def test_workers_pick_up_a_saved_server_when_a_task_starts(self) -> None:
        ToolServerBinding.objects.create(server="career_pathways", binding={"url": "https://mcp.example.org/", "authorization_token": "k"})
        task_prerun.send(sender=None, task_id="t", task=None)
        self.assertIn("career_pathways", settings.JUDGE_TOOL_SERVERS)

    def test_a_server_without_a_key_is_not_saved(self) -> None:
        response = self.save("https://mcp.example.org/", "  ")
        self.assertRedirects(response, "/settings/", fetch_redirect_response=False)
        self.assertFalse(ToolServerBinding.objects.exists())


@override_settings(STORAGES=_TEST_STORAGES)
class RunnerApiKeyTests(AdminClientMixin, TestCase):
    def test_a_new_key_is_shown_once_with_an_export_line(self) -> None:
        response = self.client.post("/settings/", {"action": "create_api_key", "name": "laptop"})
        api_key = APIKey.objects.get(name="laptop")
        key = response.context["new_key"]
        self.assertTrue(APIKey.objects.is_valid(key))
        self.assertContains(response, f"export RUNNER_API_KEY='{key}'")
        self.assertNotContains(self.client.get("/settings/"), key)
        self.assertContains(self.client.get("/settings/"), api_key.prefix)

    def test_a_read_only_key_is_made_read_only(self) -> None:
        self.client.post("/settings/", {"action": "create_api_key", "name": "dashboards", "read_only": "on"})
        self.assertTrue(ReadOnlyAPIKey.objects.filter(name="dashboards").exists())
        self.assertFalse(APIKey.objects.filter(name="dashboards").exists())

    def test_revoking_a_key(self) -> None:
        api_key, _ = APIKey.objects.create_key(name="old")
        self.client.post("/settings/", {"action": "revoke_api_key", "key_id": api_key.pk, "read_only": "0"})
        api_key.refresh_from_db()
        self.assertTrue(api_key.revoked)


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    )


@override_settings(STORAGES=_TEST_STORAGES)
class LoadContentTests(AdminClientMixin, TestCase):
    def test_a_runner_with_no_content_is_told_to_load_it_first(self) -> None:
        self.assertContains(self.client.get("/settings/"), "No bench content loaded yet.")

    def test_the_load_reminder_goes_away_once_content_is_loaded(self) -> None:
        ContentSnapshot.objects.create(commit="3f2a91c0", branch="main", vocabularies={})
        self.assertNotContains(self.client.get("/settings/"), "No bench content loaded yet.")

    def test_load_content_shows_the_loaders_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            goal_dir = root / "goals" / "explore"
            goal_dir.mkdir(parents=True)
            (goal_dir / "goal.md").write_text(f"---\nid: {uuid.uuid4()}\nname: Explore\nstatus: published\n---\nGo.\n")
            git(root, "init", "-q")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "content")
            with self.settings(CONTENT_PATH=str(root)):
                response = self.client.post("/settings/", {"action": "load_content"})
        self.assertContains(response, "goals: created=1 updated=0 skipped=0 errors=0")

    def test_missing_content_says_where_to_put_it(self) -> None:
        with self.settings(CONTENT_PATH="/nowhere/CareerBench"):
            response = self.client.post("/settings/", {"action": "load_content"})
        self.assertContains(response, "No bench content at /nowhere/CareerBench")
        self.assertContains(response, "../CareerBench")
