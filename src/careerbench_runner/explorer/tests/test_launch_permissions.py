"""Browsing needs a staff login; spending provider money also needs the model permission for it."""
from __future__ import annotations

import uuid

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase, override_settings

from careerbench_runner.content.models import GoalDefinition, Persona
from careerbench_runner.explorer.tests.test_explorer import _TEST_STORAGES
from careerbench_runner.jobs.enums import JobStatus, TranscriptStatus
from careerbench_runner.jobs.models import Message, SyntheticJob, Transcript
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.services import TargetService

User = get_user_model()


def client_for(email: str, *permissions: str, superuser: bool = False) -> Client:
    """A logged-in staff client holding exactly the given ``app_label.codename`` permissions."""
    if superuser:
        user = User.objects.create_superuser(email, password="pw")
    else:
        user = User.objects.create_user(email, password="pw", is_staff=True)
        for permission in permissions:
            app_label, codename = permission.split(".")
            user.user_permissions.add(Permission.objects.get(content_type__app_label=app_label, codename=codename))
    client = Client()
    client.force_login(user)
    return client


@override_settings(STORAGES=_TEST_STORAGES)
class LaunchPermissionTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        goal = GoalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="explore", name="Explore", body="Explore.", content_hash="h"
        )
        self.job = SyntheticJob.objects.create(
            name="Week 1", status=JobStatus.PARTIAL, target=TargetService().default(), auto_evaluate=False
        )
        done = Transcript.objects.create(
            parent_job=self.job, persona=persona, goal=goal, status=TranscriptStatus.COMPLETED, message_count=1
        )
        Message.objects.create(transcript=done, type="learner", text_content="Hi", sequence_number=1)
        Transcript.objects.create(parent_job=self.job, persona=persona, goal=goal, status=TranscriptStatus.FAILED)
        self.viewer = client_for("viewer@example.com")

    def launch_pages(self) -> list[str]:
        return ["/jobs/new/", "/evaluations/new/", f"/jobs/{self.job.uuid}/resume/"]

    def test_a_staff_user_without_permissions_cannot_open_any_launch_page(self) -> None:
        for path in self.launch_pages():
            with self.subTest(path=path):
                self.assertEqual(self.viewer.get(path).status_code, 403)

    def test_a_staff_user_without_permissions_cannot_submit(self) -> None:
        jobs_before = SyntheticJob.objects.count()
        targets_before = Target.objects.count()
        posts = [
            ("/jobs/new/", {"action": "start"}),
            ("/evaluations/new/", {"action": "start"}),
            (f"/jobs/{self.job.uuid}/resume/", {}),
            ("/targets/", {"interface": "echo", "name": "sneaky"}),
            ("/targets/test-message/", {"interface": "echo"}),
        ]
        for path, data in posts:
            with self.subTest(path=path):
                self.assertEqual(self.viewer.post(path, data).status_code, 403)
        self.assertEqual(SyntheticJob.objects.count(), jobs_before)
        self.assertEqual(Target.objects.count(), targets_before)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, JobStatus.PARTIAL)

    def test_a_staff_user_without_permissions_can_still_browse(self) -> None:
        paths = ("/jobs/", f"/jobs/{self.job.uuid}/", "/runs/", "/targets/", "/bench/evals/", "/bench/personas/", "/bench/goals/")
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.viewer.get(path).status_code, 200)

    def test_a_staff_user_without_permissions_sees_saved_targets_but_no_form(self) -> None:
        response = self.viewer.get("/targets/")
        self.assertContains(response, "Saved targets")
        self.assertNotContains(response, "Save target")
        self.assertNotContains(response, "Send a test message")

    def test_the_targets_permission_saves_a_target(self) -> None:
        launcher = client_for("targets@example.com", "targets.add_target")
        response = launcher.post("/targets/", {"name": "my-echo", "interface": "echo", "url": "http://echo.invalid/"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Target.objects.filter(name="my-echo").exists())

    def test_launch_controls_are_hidden_from_a_staff_user_without_permissions(self) -> None:
        for path in ("/jobs/", f"/jobs/{self.job.uuid}/", "/runs/", "/targets/"):
            with self.subTest(path=path):
                response = self.viewer.get(path)
                for hidden in ("/jobs/new/", "/evaluations/new/", "/resume/"):
                    self.assertNotContains(response, f'href="{hidden}')
                    self.assertNotContains(response, hidden + '"')
                self.assertContains(response, 'href="/jobs/" class="cb-nav-link"')
                self.assertContains(response, 'href="/targets/" class="cb-nav-link"')
                self.assertNotContains(response, "Run a benchmark")

    def test_resuming_into_a_pending_auto_eval_also_needs_the_evaluate_permission(self) -> None:
        self.job.auto_evaluate = True
        self.job.save(update_fields=["auto_evaluate"])
        resume = f"/jobs/{self.job.uuid}/resume/"
        generator = client_for("generator@example.com", "jobs.add_syntheticjob")
        self.assertEqual(generator.get(resume).status_code, 403)
        self.assertEqual(generator.post(resume).status_code, 403)
        self.assertNotContains(generator.get(f"/jobs/{self.job.uuid}/"), "/resume/")
        both = client_for("both@example.com", "jobs.add_syntheticjob", "jobs.add_evalrun")
        self.assertEqual(both.get(resume).status_code, 200)
        self.assertContains(both.get(f"/jobs/{self.job.uuid}/"), "/resume/")

    def test_launch_controls_are_shown_to_a_superuser(self) -> None:
        superuser = client_for("shown@example.com", superuser=True)
        self.assertContains(superuser.get("/jobs/"), 'href="/jobs/new/')
        self.assertContains(superuser.get("/runs/"), 'href="/evaluations/new/')
        self.assertContains(superuser.get(f"/jobs/{self.job.uuid}/"), "/resume/")
        self.assertContains(superuser.get("/jobs/"), "Run a benchmark")

    def test_the_evaluate_next_step_is_hidden_from_someone_who_cannot_evaluate(self) -> None:
        self.assertNotContains(self.viewer.get(f"/jobs/{self.job.uuid}/"), "Set up an evaluation")
        launcher = client_for("launcher@example.com", superuser=True)
        self.assertContains(launcher.get(f"/jobs/{self.job.uuid}/"), "Set up an evaluation")

    def test_home_sends_a_staff_user_without_permissions_to_the_dataset_list(self) -> None:
        self.assertRedirects(self.viewer.get("/"), "/jobs/", fetch_redirect_response=False)

    def test_home_sends_a_launcher_to_the_dataset_form(self) -> None:
        launcher = client_for("dataset@example.com", "jobs.add_syntheticjob")
        self.assertRedirects(launcher.get("/"), "/jobs/new/", fetch_redirect_response=False)

    def test_each_permission_opens_only_its_own_pages(self) -> None:
        allowed = {
            "jobs.add_syntheticjob": {"/jobs/new/", f"/jobs/{self.job.uuid}/resume/"},
            "jobs.add_evalrun": {"/evaluations/new/"},
            "targets.add_target": set(),
        }
        for permission, open_paths in allowed.items():
            client = client_for(f"{permission}@example.com", permission)
            for path in self.launch_pages():
                with self.subTest(permission=permission, path=path):
                    self.assertEqual(client.get(path).status_code, 200 if path in open_paths else 403)

    def test_a_superuser_opens_every_launch_page(self) -> None:
        superuser = client_for("root@example.com", superuser=True)
        for path in self.launch_pages():
            with self.subTest(path=path):
                self.assertEqual(superuser.get(path).status_code, 200)
