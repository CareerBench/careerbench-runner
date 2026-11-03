"""The Explorer pages that change things: New target, New job with its cost review, Resume, Download JSON."""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import anthropic
import httpx
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from careerbench_runner.content.models import EvalDefinition, GoalDefinition, Persona
from careerbench_runner.explorer.tests.test_explorer import _TEST_STORAGES
from careerbench_runner.jobs.admission import ConcurrencyLimitReached
from careerbench_runner.jobs.enums import JobStatus, TranscriptStatus
from careerbench_runner.jobs.models import Message, SyntheticJob, Transcript
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.interfaces.anthropic.models import AnthropicAdvisor
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.services import TargetService

DISPATCH = "careerbench_runner.jobs.services.JobDispatcher.dispatch"
ADMISSION_CHECK = "careerbench_runner.jobs.admission.AdmissionGate.check"
ANTHROPIC_SDK = "careerbench_runner.targets.interfaces.anthropic.interface.anthropic.Anthropic"
OPENROUTER_GET = "careerbench_runner.llm.openrouter_client.httpx.get"


class StaffClientMixin:
    def setUp(self) -> None:
        super().setUp()
        User = get_user_model()
        self.staff = User.objects.create_user(email=f"{uuid.uuid4().hex[:8]}@example.com", password="pw", is_staff=True)
        self.client = Client()
        self.client.force_login(self.staff)


@override_settings(STORAGES=_TEST_STORAGES)
class StaffOnlyTests(TestCase):
    def test_every_action_page_needs_a_staff_login(self) -> None:
        job = SyntheticJob.objects.create(name="j", target=TargetService().default())
        client = Client()
        for path in ("/targets/", "/targets/new/", "/jobs/new/", f"/jobs/{job.uuid}/resume/", f"/jobs/{job.uuid}/export.json"):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/admin/", response["Location"])


def anthropic_sdk_listing(*models: tuple[str, str]) -> MagicMock:
    sdk = MagicMock()
    sdk.models.list.return_value = [SimpleNamespace(id=model_id, display_name=name) for model_id, name in models]
    return sdk


def openrouter_listing(*model_ids: str) -> httpx.Response:
    catalogue = [{"id": model_id, "name": f"Name of {model_id}"} for model_id in model_ids]
    return httpx.Response(200, json={"data": catalogue}, request=httpx.Request("GET", "https://openrouter.test/api/v1/models"))


@override_settings(
    STORAGES=_TEST_STORAGES,
    ANTHROPIC_API_KEY="test-key",
    ANTHROPIC_BASE_URL="https://anthropic.test",
    OPENROUTER_BASE_URL="https://openrouter.test/api/v1",
)
class TargetPagesTests(StaffClientMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        # Model suggestions are cached across requests; start every test with fresh provider lists.
        cache.clear()
        anthropic_patcher = patch(ANTHROPIC_SDK, return_value=anthropic_sdk_listing(("claude-sonnet-4-6", "Claude Sonnet 4.6")))
        self.anthropic_sdk = anthropic_patcher.start()
        self.addCleanup(anthropic_patcher.stop)
        openrouter_patcher = patch(OPENROUTER_GET, return_value=openrouter_listing("anthropic/claude-sonnet-4.6"))
        self.openrouter_get = openrouter_patcher.start()
        self.addCleanup(openrouter_patcher.stop)

    def test_the_model_field_suggests_each_providers_models(self) -> None:
        response = self.client.get("/targets/new/")
        self.assertContains(response, '<datalist id="models-anthropic">')
        self.assertContains(response, '<option value="claude-sonnet-4-6">Claude Sonnet 4.6</option>', html=True)
        self.assertContains(response, '<datalist id="models-openrouter">')
        self.assertContains(response, '<option value="anthropic/claude-sonnet-4.6">Name of anthropic/claude-sonnet-4.6</option>', html=True)
        self.assertContains(response, "Suggestions from Anthropic's list of 1 model.")

    def test_model_lists_are_cached_between_page_loads(self) -> None:
        self.client.get("/targets/new/")
        self.client.get("/targets/new/")
        self.assertEqual(self.anthropic_sdk.return_value.models.list.call_count, 1)
        self.assertEqual(self.openrouter_get.call_count, 1)

    def test_an_unreachable_provider_leaves_a_plain_text_box(self) -> None:
        self.openrouter_get.side_effect = httpx.ConnectError("no route to host")
        response = self.client.get("/targets/new/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Couldn&#x27;t load OpenRouter&#x27;s model list (no route to host).")
        self.assertContains(response, '<option value="claude-sonnet-4-6">Claude Sonnet 4.6</option>', html=True)
        self.client.get("/targets/new/")
        self.assertEqual(self.openrouter_get.call_count, 2, "a failed list must not be cached")

    @override_settings(ANTHROPIC_API_KEY="")
    def test_without_an_anthropic_key_there_are_no_anthropic_suggestions(self) -> None:
        response = self.client.get("/targets/new/")
        self.assertContains(response, "Add an Anthropic key on the Settings page to get model suggestions.")
        self.anthropic_sdk.assert_not_called()

    def test_the_list_shows_targets_with_their_model(self) -> None:
        target = Target.objects.create(name="claude-advisor", interface="anthropic", url="https://anthropic.test", status=TargetStatus.READY)
        AnthropicAdvisor.objects.create(target=target, model="claude-sonnet-4-6", effort="low")
        response = self.client.get("/targets/")
        self.assertContains(response, "claude-advisor")
        self.assertContains(response, "claude-sonnet-4-6")
        self.assertContains(response, f"/jobs/new/?target={target.uuid}")

    def test_a_static_target_is_created_from_its_url(self) -> None:
        response = self.client.post("/targets/new/", {"name": "my-echo", "interface": "echo", "url": "http://echo.invalid/"})
        self.assertRedirects(response, "/targets/", fetch_redirect_response=False)
        target = Target.objects.get(name="my-echo")
        self.assertEqual((target.url, target.status), ("http://echo.invalid", TargetStatus.READY))

    def test_an_anthropic_target_is_created_with_its_settings(self) -> None:
        with patch(ANTHROPIC_SDK, return_value=MagicMock()):
            response = self.client.post(
                "/targets/new/",
                {"name": "claude", "interface": "anthropic", "model": "claude-sonnet-4-6", "effort": "medium", "max_tokens": "600"},
            )
        self.assertRedirects(response, "/targets/", fetch_redirect_response=False)
        advisor = AnthropicAdvisor.objects.get(target__name="claude")
        self.assertEqual((advisor.model, advisor.effort, advisor.max_tokens), ("claude-sonnet-4-6", "medium", 600))

    def test_a_missing_effort_is_shown_on_the_form(self) -> None:
        with patch(ANTHROPIC_SDK, return_value=MagicMock()):
            response = self.client.post("/targets/new/", {"name": "claude", "interface": "anthropic", "model": "claude-sonnet-4-6"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "effort must be one of none, low, medium, high")
        self.assertFalse(Target.objects.filter(name="claude").exists())

    def test_an_unknown_model_is_shown_on_the_form(self) -> None:
        response404 = httpx.Response(404, request=httpx.Request("GET", "https://anthropic.test/v1/models/claude-typo"))
        sdk = MagicMock()
        sdk.models.retrieve.side_effect = anthropic.NotFoundError("not found", response=response404, body=None)
        with patch(ANTHROPIC_SDK, return_value=sdk):
            response = self.client.post(
                "/targets/new/", {"name": "claude", "interface": "anthropic", "model": "claude-typo", "effort": "none"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Anthropic does not serve a model called")
        self.assertFalse(Target.objects.filter(name="claude").exists())

    def test_bad_json_options_are_a_form_error(self) -> None:
        response = self.client.post("/targets/new/", {"name": "x", "interface": "echo", "url": "http://x", "options_json": "{nope"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Not valid JSON")
        self.assertFalse(Target.objects.filter(name="x").exists())


@override_settings(STORAGES=_TEST_STORAGES)
class NewJobTests(StaffClientMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        self.goal = GoalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="explore", name="Explore careers", body="Explore.", content_hash="h"
        )

    def job_data(self, target: Target, action: str, **overrides) -> dict:
        data = {
            "job_name": "first-job",
            "target": str(target.uuid),
            "personas": [str(self.persona.pk)],
            "goals": [str(self.goal.pk)],
            "multiplier": "2",
            "action": action,
        }
        data.update(overrides)
        return data

    def test_the_form_lists_content_and_creates_the_default_target(self) -> None:
        response = self.client.get("/jobs/new/")
        self.assertContains(response, "learner")
        self.assertContains(response, "Explore careers")
        self.assertTrue(Target.objects.filter(name="echo").exists())

    def test_review_names_the_paid_calls_and_starts_nothing(self) -> None:
        target = TargetService().default()
        response = self.client.post("/jobs/new/", self.job_data(target, "review"))
        self.assertContains(response, "This will incur costs")
        self.assertContains(response, "2 conversations")
        self.assertContains(response, "No advisor cost")
        self.assertContains(response, "Persona")
        self.assertNotContains(response, "Judges")
        self.assertFalse(SyntheticJob.objects.filter(name="first-job").exists())

    def make_eval(self, slug: str, applicability: str = "") -> EvalDefinition:
        return EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug=slug, name=slug, status="published",
            judge_body="Judge it.", applicability_body=applicability, content_hash="h",
        )

    def test_every_list_has_select_all_and_clear(self) -> None:
        self.make_eval("warmth")
        response = self.client.get("/jobs/new/")
        for name in ("personas", "goals", "evals"):
            with self.subTest(name=name):
                self.assertContains(response, f'data-check-all="{name}"')
                self.assertContains(response, f'data-check-none="{name}"')

    def test_review_of_an_anthropic_target_names_its_model_and_account(self) -> None:
        target = Target.objects.create(name="claude", interface="anthropic", url="https://anthropic.test", status=TargetStatus.READY)
        AnthropicAdvisor.objects.create(target=target, model="claude-sonnet-4-6", effort="high", max_tokens=800)
        warmth = self.make_eval("warmth")
        response = self.client.post(
            "/jobs/new/", self.job_data(target, "review", auto_evaluate="on", evals=[str(warmth.pk)])
        )
        self.assertContains(response, "your Anthropic account: claude-sonnet-4-6, thinking at high effort")
        self.assertContains(response, "Judges")

    @override_settings(
        JUDGE_PANEL=[{"provider": "anthropic", "model_identifier": "claude-opus-4-6"}],
        APPLICABILITY_LLM="claude-sonnet-4-6",
    )
    def test_review_counts_only_the_selected_evals(self) -> None:
        gated_a = self.make_eval("gated-a", "Applies when...")
        self.make_eval("gated-b", "Applies when...")
        always = self.make_eval("always")
        target = TargetService().default()
        chosen = [str(gated_a.pk), str(always.pk)]
        response = self.client.post("/jobs/new/", self.job_data(target, "review", auto_evaluate="on", evals=chosen))
        self.assertContains(response, "each of the 2 conversations is scored against the 2 selected evals, 2 × 2 = 4 pairs.")
        self.assertContains(response, "1 of those evals first asks claude-sonnet-4-6 whether it applies (up to 2 calls).")
        self.assertContains(response, "judged by claude-opus-4-6 (Anthropic) (up to 4 calls)")

    def test_auto_evaluate_needs_at_least_one_eval(self) -> None:
        self.make_eval("warmth")
        target = TargetService().default()
        response = self.client.post("/jobs/new/", self.job_data(target, "review", auto_evaluate="on"))
        self.assertContains(response, "Choose at least one eval, or turn Auto-evaluate off.")
        self.assertNotContains(response, "This will incur costs")

    def test_the_job_stores_only_the_selected_evals(self) -> None:
        warmth = self.make_eval("warmth")
        self.make_eval("accuracy")
        target = TargetService().default()
        with patch(DISPATCH):
            self.client.post(
                "/jobs/new/", self.job_data(target, "start", auto_evaluate="on", evals=[str(warmth.pk)])
            )
        job = SyntheticJob.objects.get(name="first-job")
        self.assertTrue(job.auto_evaluate)
        self.assertEqual(job.eval_spec, {"eval_ids": [str(warmth.content_id)]})

    def test_evals_ticked_while_auto_evaluate_is_off_are_ignored(self) -> None:
        warmth = self.make_eval("warmth")
        target = TargetService().default()
        with patch(DISPATCH):
            self.client.post("/jobs/new/", self.job_data(target, "start", evals=[str(warmth.pk)]))
        job = SyntheticJob.objects.get(name="first-job")
        self.assertFalse(job.auto_evaluate)
        self.assertIsNone(job.eval_spec)

    def test_confirming_starts_the_job_without_auto_evaluate(self) -> None:
        target = TargetService().default()
        with patch(DISPATCH) as dispatch:
            response = self.client.post("/jobs/new/", self.job_data(target, "start"))
        job = SyntheticJob.objects.get(name="first-job")
        self.assertRedirects(response, f"/jobs/{job.uuid}/", fetch_redirect_response=False)
        self.assertFalse(job.auto_evaluate)
        self.assertEqual(job.transcripts.count(), 2)
        dispatch.assert_called_once()

    def test_a_full_queue_is_shown_on_the_form(self) -> None:
        target = TargetService().default()
        with patch(ADMISSION_CHECK, side_effect=ConcurrencyLimitReached(20, 20, "gen")), patch(DISPATCH) as dispatch:
            response = self.client.post("/jobs/new/", self.job_data(target, "start"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Queue gen is at its concurrency cap (20/20)")
        self.assertFalse(SyntheticJob.objects.filter(name="first-job").exists())
        dispatch.assert_not_called()

    def test_back_returns_to_the_filled_form(self) -> None:
        target = TargetService().default()
        response = self.client.post("/jobs/new/", self.job_data(target, "edit"))
        self.assertContains(response, 'value="first-job"')
        self.assertContains(response, "Review costs")

    def test_missing_choices_are_form_errors(self) -> None:
        target = TargetService().default()
        response = self.client.post("/jobs/new/", self.job_data(target, "review", personas=[]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "This field is required")
        self.assertNotContains(response, "This will incur costs")


@override_settings(STORAGES=_TEST_STORAGES)
class ResumeAndExportTests(StaffClientMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        goal = GoalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="explore", name="Explore", body="Explore.", content_hash="h"
        )
        self.job = SyntheticJob.objects.create(
            name="Week 1", status=JobStatus.PARTIAL, target=TargetService().default(), auto_evaluate=False
        )
        self.done = Transcript.objects.create(
            parent_job=self.job, persona=persona, goal=goal, status=TranscriptStatus.COMPLETED, message_count=1
        )
        Message.objects.create(transcript=self.done, type="learner", text_content="Hi", sequence_number=1)
        self.failed = Transcript.objects.create(
            parent_job=self.job, persona=persona, goal=goal, status=TranscriptStatus.FAILED
        )

    def test_resume_shows_the_cost_review_first(self) -> None:
        response = self.client.get(f"/jobs/{self.job.uuid}/resume/")
        self.assertContains(response, "This will incur costs")
        self.assertContains(response, "1 conversation ")
        self.failed.refresh_from_db()
        self.assertEqual(self.failed.status, TranscriptStatus.FAILED)

    def test_resume_review_counts_the_jobs_stored_eval_selection(self) -> None:
        chosen = EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="warmth", name="warmth", status="published", judge_body="j", content_hash="h"
        )
        EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="accuracy", name="accuracy", status="published", judge_body="j", content_hash="h"
        )
        SyntheticJob.objects.filter(pk=self.job.pk).update(
            auto_evaluate=True, eval_spec={"eval_ids": [str(chosen.content_id)]}
        )
        response = self.client.get(f"/jobs/{self.job.uuid}/resume/")
        self.assertContains(response, "scored against the 1 selected eval, 2 × 1 = 2 pairs.")

    def test_confirming_resets_and_redispatches_the_failed_conversation(self) -> None:
        with patch(DISPATCH) as dispatch:
            response = self.client.post(f"/jobs/{self.job.uuid}/resume/")
        self.assertRedirects(response, f"/jobs/{self.job.uuid}/", fetch_redirect_response=False)
        self.failed.refresh_from_db()
        self.assertEqual(self.failed.status, TranscriptStatus.PENDING)
        dispatch.assert_called_once()

    def test_a_finished_job_has_nothing_to_resume(self) -> None:
        self.failed.delete()
        response = self.client.get(f"/jobs/{self.job.uuid}/resume/")
        self.assertRedirects(response, f"/jobs/{self.job.uuid}/", fetch_redirect_response=False)

    def test_the_detail_page_offers_resume_and_download(self) -> None:
        response = self.client.get(f"/jobs/{self.job.uuid}/")
        self.assertContains(response, f"/jobs/{self.job.uuid}/resume/")
        self.assertContains(response, f"/jobs/{self.job.uuid}/export.json")

    def test_export_downloads_every_transcript_with_messages(self) -> None:
        response = self.client.get(f"/jobs/{self.job.uuid}/export.json")
        self.assertEqual(response.status_code, 200)
        self.assertIn('attachment; filename="week-1-', response["Content-Disposition"])
        payload = json.loads(response.content)
        self.assertEqual(payload["synthetic_job_id"], str(self.job.uuid))
        self.assertEqual(len(payload["transcripts"]["items"]), 2)
        by_status = {item["status"]: item for item in payload["transcripts"]["items"]}
        self.assertEqual(by_status["completed"]["messages"][0]["text_content"], "Hi")
