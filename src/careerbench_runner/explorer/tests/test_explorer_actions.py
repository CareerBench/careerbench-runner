"""The Explorer pages that change things: New target, New job with its cost review, Resume, Download JSON."""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import anthropic
import httpx
from django import forms as django_forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from careerbench_runner.content.models import EvalDefinition, GoalDefinition, Persona
from careerbench_runner.explorer.tests.test_explorer import _TEST_STORAGES
from careerbench_runner.jobs.admission import ConcurrencyLimitReached
from careerbench_runner.jobs.enums import JobStatus, TranscriptStatus
from careerbench_runner.jobs.models import EvalRun, Message, SyntheticJob, Transcript
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.interfaces.anthropic.models import AnthropicAdvisor
from careerbench_runner.targets.interfaces.echo.interface import EchoInterface
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.registry import registry
from careerbench_runner.targets.services import TargetService

DISPATCH = "careerbench_runner.jobs.services.JobDispatcher.dispatch"
ADMISSION_CHECK = "careerbench_runner.jobs.admission.AdmissionGate.check"
ANTHROPIC_SDK = "careerbench_runner.targets.interfaces.anthropic.interface.anthropic.Anthropic"
OPENROUTER_GET = "careerbench_runner.llm.openrouter_client.httpx.get"


class StaffClientMixin:
    def setUp(self) -> None:
        super().setUp()
        User = get_user_model()
        self.staff = User.objects.create_superuser(email=f"{uuid.uuid4().hex[:8]}@example.com", password="pw")
        self.client = Client()
        self.client.force_login(self.staff)


@override_settings(STORAGES=_TEST_STORAGES)
class StaffOnlyTests(TestCase):
    def test_every_action_page_needs_a_staff_login(self) -> None:
        job = SyntheticJob.objects.create(name="j", target=TargetService().default())
        client = Client()
        for path in ("/targets/", "/jobs/new/", "/evaluations/new/", f"/jobs/{job.uuid}/resume/", f"/jobs/{job.uuid}/export.json"):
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
        response = self.client.get("/targets/")
        self.assertContains(response, '<datalist id="models-anthropic">')
        self.assertContains(response, '<option value="claude-sonnet-4-6">Claude Sonnet 4.6</option>', html=True)
        self.assertContains(response, '<datalist id="models-openrouter">')
        self.assertContains(response, '<option value="anthropic/claude-sonnet-4.6">Name of anthropic/claude-sonnet-4.6</option>', html=True)
        self.assertContains(response, "Suggestions from Anthropic's list of 1 model.")

    def test_model_lists_are_cached_between_page_loads(self) -> None:
        self.client.get("/targets/")
        self.client.get("/targets/")
        self.assertEqual(self.anthropic_sdk.return_value.models.list.call_count, 1)
        self.assertEqual(self.openrouter_get.call_count, 1)

    def test_an_unreachable_provider_leaves_a_plain_text_box(self) -> None:
        self.openrouter_get.side_effect = httpx.ConnectError("no route to host")
        response = self.client.get("/targets/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Couldn&#x27;t load OpenRouter&#x27;s model list (no route to host).")
        self.assertContains(response, '<option value="claude-sonnet-4-6">Claude Sonnet 4.6</option>', html=True)
        self.client.get("/targets/")
        self.assertEqual(self.openrouter_get.call_count, 2, "a failed list must not be cached")

    @override_settings(ANTHROPIC_API_KEY="")
    def test_without_an_anthropic_key_there_are_no_anthropic_suggestions(self) -> None:
        response = self.client.get("/targets/")
        self.assertContains(response, "Add an Anthropic key on the Settings page to get model suggestions.")
        self.anthropic_sdk.assert_not_called()

    def test_the_old_new_target_url_redirects_to_the_targets_page(self) -> None:
        response = self.client.get("/targets/new/")
        self.assertRedirects(response, "/targets/", fetch_redirect_response=False)

    def test_the_page_offers_each_interface_as_a_tile(self) -> None:
        response = self.client.get("/targets/")
        self.assertContains(response, "1 &middot; Interface")
        self.assertContains(response, 'name="interface" value="anthropic" data-title="Anthropic" checked')
        self.assertContains(response, 'name="interface" value="echo"')
        self.assertContains(response, "Send a test message")
        self.assertContains(response, 'data-testable="')

    def test_the_list_shows_targets_with_their_model(self) -> None:
        target = Target.objects.create(name="claude-advisor", interface="anthropic", url="https://anthropic.test", status=TargetStatus.READY)
        AnthropicAdvisor.objects.create(target=target, model="claude-sonnet-4-6", effort="low")
        response = self.client.get("/targets/")
        self.assertContains(response, "claude-advisor")
        self.assertContains(response, "claude-sonnet-4-6")
        self.assertContains(response, f"/jobs/new/?target={target.uuid}")

    def test_a_static_target_is_created_from_its_url(self) -> None:
        response = self.client.post("/targets/", {"name": "my-echo", "interface": "echo", "url": "http://echo.invalid/"})
        target = Target.objects.get(name="my-echo")
        self.assertRedirects(response, f"/targets/?saved={target.uuid}", fetch_redirect_response=False)
        self.assertEqual((target.url, target.status), ("http://echo.invalid", TargetStatus.READY))

    def test_a_saved_target_points_to_generating_a_dataset(self) -> None:
        target = Target.objects.create(name="my-echo", interface="echo", url="http://echo.invalid", status=TargetStatus.READY)
        response = self.client.get(f"/targets/?saved={target.uuid}")
        self.assertContains(response, "Generate a dataset with my-echo")
        self.assertContains(response, f'href="/jobs/new/?target={target.uuid}" class="cb-btn-primary"')

    def test_no_next_step_without_a_ready_saved_target(self) -> None:
        pending = Target.objects.create(name="booting", interface="echo", url="http://echo.invalid", status=TargetStatus.PROVISIONING)
        for query in ("", "?saved=not-a-uuid", f"?saved={pending.uuid}"):
            with self.subTest(query=query):
                response = self.client.get(f"/targets/{query}")
                self.assertNotContains(response, "Next step")

    def test_an_anthropic_target_is_created_with_its_settings(self) -> None:
        with patch(ANTHROPIC_SDK, return_value=MagicMock()):
            response = self.client.post(
                "/targets/",
                {"name": "claude", "interface": "anthropic", "model": "claude-sonnet-4-6", "effort": "medium", "max_tokens": "600"},
            )
        advisor = AnthropicAdvisor.objects.get(target__name="claude")
        self.assertRedirects(response, f"/targets/?saved={advisor.target.uuid}", fetch_redirect_response=False)
        self.assertEqual((advisor.model, advisor.effort, advisor.max_tokens), ("claude-sonnet-4-6", "medium", 600))

    def test_a_missing_effort_is_shown_on_the_form(self) -> None:
        with patch(ANTHROPIC_SDK, return_value=MagicMock()):
            response = self.client.post("/targets/", {"name": "claude", "interface": "anthropic", "model": "claude-sonnet-4-6"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "effort must be one of none, low, medium, high")
        self.assertFalse(Target.objects.filter(name="claude").exists())

    def test_an_unknown_model_is_shown_on_the_form(self) -> None:
        response404 = httpx.Response(404, request=httpx.Request("GET", "https://anthropic.test/v1/models/claude-typo"))
        sdk = MagicMock()
        sdk.models.retrieve.side_effect = anthropic.NotFoundError("not found", response=response404, body=None)
        with patch(ANTHROPIC_SDK, return_value=sdk):
            response = self.client.post(
                "/targets/", {"name": "claude", "interface": "anthropic", "model": "claude-typo", "effort": "none"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Anthropic does not serve a model called")
        self.assertFalse(Target.objects.filter(name="claude").exists())

    def test_bad_json_options_are_a_form_error(self) -> None:
        response = self.client.post("/targets/", {"name": "x", "interface": "echo", "url": "http://x", "options_json": "{nope"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Not valid JSON")
        self.assertFalse(Target.objects.filter(name="x").exists())

    def test_an_echo_test_message_replies_without_saving_anything(self) -> None:
        response = self.client.post("/targets/test-message/", {"interface": "echo"})
        self.assertContains(response, "Connected &middot; replied in 0.0s")
        self.assertContains(response, "You said: Hi!")
        self.assertFalse(Target.objects.filter(interface="echo").exclude(name="echo").exists())

    def test_a_test_message_reports_bad_options(self) -> None:
        response = self.client.post("/targets/test-message/", {"interface": "echo", "options_json": '{"prefix": "x"}'})
        self.assertContains(response, "The test message failed")
        self.assertContains(response, "echo targets take no options")

    @override_settings(ANTHROPIC_API_KEY="")
    def test_a_test_message_without_a_provider_key_links_to_settings(self) -> None:
        response = self.client.post(
            "/targets/test-message/", {"interface": "anthropic", "model": "claude-sonnet-4-6", "effort": "none"}
        )
        self.assertContains(response, "ANTHROPIC_API_KEY is not set in this deployment")
        self.assertContains(response, 'href="/settings/#step-keys"')

    def test_saved_targets_show_how_often_they_were_used(self) -> None:
        target = TargetService().default()
        SyntheticJob.objects.create(name="first", target=target)
        SyntheticJob.objects.create(name="second", target=target)
        response = self.client.get("/targets/")
        self.assertContains(response, "2 datasets · last used")


@override_settings(STORAGES=_TEST_STORAGES)
class NewJobTests(StaffClientMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        openrouter_patcher = patch(OPENROUTER_GET, return_value=openrouter_listing("meta-llama/llama-4-maverick"))
        openrouter_patcher.start()
        self.addCleanup(openrouter_patcher.stop)
        self.persona = Persona.objects.create(
            user_persona="A learner.", slug="learner", name="Curious learner", labels={"career_stage": "college"}
        )
        self.goal = GoalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="explore", name="Explore careers", body="Explore.", content_hash="h"
        )

    def job_data(self, target: Target, action: str, **overrides) -> dict:
        data = {
            "job_name": "first-job",
            "target": str(target.uuid),
            "persona_mode": "pick",
            "personas": [str(self.persona.uuid)],
            "goal_mode": "pick",
            "goals": [str(self.goal.uuid)],
            "pair_mode": "all",
            "multiplier": "2",
            "max_turns": "6",
            "learner_provider": settings.PERSONA_LLM_PROVIDER,
            "learner_model": settings.PERSONA_ROLEPLAYING_LLM,
            "action": action,
        }
        data.update(overrides)
        return data

    def test_the_form_lists_content_and_preselects_the_default_target(self) -> None:
        response = self.client.get("/jobs/new/")
        self.assertContains(response, "Curious learner")
        self.assertContains(response, "Explore careers")
        echo = Target.objects.get(name="echo")
        self.assertContains(response, f'value="{echo.uuid}" data-title="echo" checked')
        self.assertContains(response, "Personas &middot; <span data-pool-count>1 of 1</span>", html=False)

    def test_the_learner_model_field_suggests_models(self) -> None:
        response = self.client.get("/jobs/new/")
        self.assertContains(response, '<datalist id="learner-models-openrouter">')
        self.assertContains(response, 'value="meta-llama/llama-4-maverick"')

    def test_the_choose_list_links_each_item_to_its_bench_page(self) -> None:
        response = self.client.get("/jobs/new/")
        self.assertContains(response, 'href="/bench/personas/learner/"')
        self.assertContains(response, 'href="/bench/goals/explore/"')

    def test_review_names_the_paid_calls_and_starts_nothing(self) -> None:
        target = TargetService().default()
        response = self.client.post("/jobs/new/", self.job_data(target, "review"))
        self.assertContains(response, "This will incur costs")
        self.assertContains(response, "2 conversations")
        self.assertContains(response, "No advisor cost")
        self.assertContains(response, "Persona")
        self.assertNotContains(response, "Judges")
        self.assertFalse(SyntheticJob.objects.filter(name="first-job").exists())

    def test_review_of_an_anthropic_target_names_its_model_and_account(self) -> None:
        target = Target.objects.create(name="claude", interface="anthropic", url="https://anthropic.test", status=TargetStatus.READY)
        AnthropicAdvisor.objects.create(target=target, model="claude-sonnet-4-6", effort="high", max_tokens=800)
        response = self.client.post("/jobs/new/", self.job_data(target, "review"))
        self.assertContains(response, "your Anthropic account: claude-sonnet-4-6, thinking at high effort")

    def test_confirming_starts_the_job_with_its_max_turns(self) -> None:
        target = TargetService().default()
        with patch(DISPATCH) as dispatch:
            response = self.client.post("/jobs/new/", self.job_data(target, "start"))
        job = SyntheticJob.objects.get(name="first-job")
        self.assertRedirects(response, f"/jobs/{job.uuid}/", fetch_redirect_response=False)
        self.assertFalse(job.auto_evaluate)
        self.assertEqual(job.transcripts.count(), 2)
        self.assertEqual(job.generation_spec, {"max_turns": 6})
        dispatch.assert_called_once()

    def test_an_empty_name_defaults_to_the_target_and_todays_date(self) -> None:
        target = TargetService().default()
        today = timezone.localdate()
        expected = f"{target.name} · {today:%b} {today.day}"
        with patch(DISPATCH):
            self.client.post("/jobs/new/", self.job_data(target, "start", job_name=""))
        job = SyntheticJob.objects.get()
        self.assertEqual(job.name, expected)

    def test_a_taken_default_job_name_gets_a_v2_suffix(self) -> None:
        target = TargetService().default()
        today = timezone.localdate()
        base = f"{target.name} · {today:%b} {today.day}"
        SyntheticJob.objects.create(name=base, target=target)
        with patch(DISPATCH):
            self.client.post("/jobs/new/", self.job_data(target, "start", job_name=""))
        job = SyntheticJob.objects.exclude(name=base).get()
        self.assertEqual(job.name, f"{base} · v2")

    def test_all_published_uses_every_published_persona_and_skips_drafts(self) -> None:
        Persona.objects.create(user_persona="Another.", slug="another", name="Another learner")
        Persona.objects.create(user_persona="Draft.", slug="draft", name="Draft learner", status="proposed")
        target = TargetService().default()
        with patch(DISPATCH):
            self.client.post("/jobs/new/", self.job_data(target, "start", persona_mode="all", personas=[]))
        job = SyntheticJob.objects.get(name="first-job")
        slugs = set(job.transcripts.values_list("persona__slug", flat=True))
        self.assertEqual(slugs, {"learner", "another"})

    def test_filter_by_label_resolves_to_the_matching_personas(self) -> None:
        Persona.objects.create(user_persona="Mid.", slug="mid", name="Mid-career", labels={"career_stage": "mid_career"})
        target = TargetService().default()
        data = self.job_data(target, "start", persona_mode="label", persona_label=["career_stage:college"], personas=[])
        with patch(DISPATCH):
            self.client.post("/jobs/new/", data)
        job = SyntheticJob.objects.get(name="first-job")
        slugs = set(job.transcripts.values_list("persona__slug", flat=True))
        self.assertEqual(slugs, {"learner"})

    def test_labels_that_match_nothing_are_a_form_error(self) -> None:
        target = TargetService().default()
        data = self.job_data(target, "review", persona_mode="label", persona_label=["career_stage:retired"])
        response = self.client.post("/jobs/new/", data)
        self.assertContains(response, "No published personas match these labels.")
        self.assertNotContains(response, "This will incur costs")

    def test_a_seeded_sample_is_stored_on_the_job(self) -> None:
        GoalDefinition.objects.create(content_id=uuid.uuid4(), slug="resume", name="Build a resume", body="R.", content_hash="h")
        target = TargetService().default()
        data = self.job_data(target, "start", goal_mode="all", goals=[], pair_mode="sample", sample_size="1", seed="7", multiplier="1")
        with patch(DISPATCH):
            self.client.post("/jobs/new/", data)
        job = SyntheticJob.objects.get(name="first-job")
        self.assertEqual(job.transcripts.count(), 1)
        self.assertEqual(job.generation_spec["seed"], 7)
        self.assertEqual(job.generation_spec["pairs_available"], 2)

    def test_a_sample_larger_than_the_pairs_is_a_form_error(self) -> None:
        target = TargetService().default()
        response = self.client.post("/jobs/new/", self.job_data(target, "review", pair_mode="sample", sample_size="5"))
        self.assertContains(response, "Only 1 pairs match the current personas and goals.")

    @override_settings(OPENROUTER_API_KEY="test-key")
    def test_a_different_learner_model_is_stored_on_the_job(self) -> None:
        target = TargetService().default()
        data = self.job_data(target, "start", learner_provider="openrouter", learner_model="meta-llama/llama-4-maverick")
        with patch(DISPATCH), patch("careerbench_runner.llm.openrouter_client.check_model_exists"):
            self.client.post("/jobs/new/", data)
        job = SyntheticJob.objects.get(name="first-job")
        self.assertEqual((job.persona_llm["provider"], job.persona_llm["model_identifier"]), ("openrouter", "meta-llama/llama-4-maverick"))

    def test_the_review_keeps_every_choice_for_the_start_step(self) -> None:
        target = TargetService().default()
        data = self.job_data(target, "review", persona_mode="label", persona_label=["career_stage:college"], personas=[])
        response = self.client.post("/jobs/new/", data)
        self.assertContains(response, '<input type="hidden" name="persona_label" value="career_stage:college"', html=False)
        self.assertContains(response, '<input type="hidden" name="max_turns" value="6"', html=False)

    def test_recent_datasets_show_progress(self) -> None:
        job = SyntheticJob.objects.create(name="november-pilot", status=JobStatus.IN_PROGRESS, target=TargetService().default())
        Transcript.objects.create(parent_job=job, persona=self.persona, goal=self.goal, status=TranscriptStatus.COMPLETED)
        Transcript.objects.create(parent_job=job, persona=self.persona, goal=self.goal, status=TranscriptStatus.PENDING)
        response = self.client.get("/jobs/new/")
        self.assertContains(response, "november-pilot")
        self.assertContains(response, "echo · 1 of 2 done")
        self.assertContains(response, 'aria-valuenow="50"')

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

    def test_ticking_nothing_in_choose_mode_is_a_form_error(self) -> None:
        target = TargetService().default()
        response = self.client.post("/jobs/new/", self.job_data(target, "review", personas=[]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Tick at least one persona.")
        self.assertNotContains(response, "This will incur costs")


START_EVAL_RUN = "careerbench_runner.evals.tasks.start_eval_run.delay"


@override_settings(
    STORAGES=_TEST_STORAGES,
    JUDGE_PANEL=[{"provider": "anthropic", "model_identifier": "claude-opus-4-6"}],
    APPLICABILITY_LLM="claude-sonnet-4-6",
    JUDGE_MODE="sync",
)
class EvaluateDatasetTests(StaffClientMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        goal = GoalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="explore", name="Explore", body="Explore.", content_hash="h"
        )
        self.job = SyntheticJob.objects.create(name="coach-baseline", status=JobStatus.COMPLETED, target=TargetService().default())
        for _ in range(2):
            Transcript.objects.create(parent_job=self.job, persona=persona, goal=goal, status=TranscriptStatus.COMPLETED)
        self.critical = self.make_eval("safety", labels={"priority": "critical"})
        self.core = self.make_eval("warmth", labels={"priority": "core"}, applicability="Applies when...")
        self.draft = self.make_eval("draft-eval", labels={"priority": "critical"}, status="proposed")

    def make_eval(
        self, slug: str, labels: dict, status: str = "published", applicability: str = "", judge_config=None, gate_config=None
    ) -> EvalDefinition:
        return EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug=slug, name=slug, status=status, labels=labels,
            judge_body="Judge it.", applicability_body=applicability, content_hash="h", judge_config=judge_config,
            applicability_judge_config=gate_config,
        )

    def eval_data(self, action: str, **overrides) -> dict:
        data = {
            "dataset": str(self.job.uuid),
            "eval_mode": "all",
            "judge_source": "configured",
            "judge_model": "claude-opus-4-6",
            "judge_effort": "",
            "judge_mode": "batch",
            "run_name": "",
            "action": action,
        }
        data.update(overrides)
        return data

    def start(self, data: dict) -> tuple:
        with patch(ADMISSION_CHECK), patch(START_EVAL_RUN) as delay:
            response = self.client.post("/evaluations/new/", data)
        return response, delay

    def test_the_page_lists_datasets_and_disables_ones_still_generating(self) -> None:
        SyntheticJob.objects.create(name="still-going", status=JobStatus.IN_PROGRESS, target=TargetService().default())
        response = self.client.get("/evaluations/new/")
        self.assertContains(response, "Evaluate a dataset")
        self.assertContains(
            response,
            f'value="{self.job.uuid}" data-title="coach-baseline" data-target="{self.job.target.name}" data-conversations="2" checked',
        )
        self.assertContains(response, "Still generating")
        self.assertContains(response, "(1 proposed)")
        self.assertContains(response, "Criteria <span class=\"text-[15px] font-normal text-subtle\">&middot; <span data-pool-count>2 of 2</span>", html=False)

    def test_review_spells_out_the_pairs_and_starts_nothing(self) -> None:
        response = self.client.post("/evaluations/new/", self.eval_data("review"))
        self.assertContains(response, "This will incur costs")
        self.assertContains(response, "2 finished conversations × 2 evals = 4 pairs.")
        self.assertContains(response, "Estimated cost")
        self.assertContains(response, "claude-opus-4-6 (Anthropic)")
        self.assertFalse(EvalRun.objects.exists())

    def test_an_evals_own_judge_config_is_named_in_the_review(self) -> None:
        self.make_eval("voted", labels={}, judge_config={"type": "majority_vote", "model": "anthropic/claude-opus-4-6", "votes": 3})
        response = self.client.post("/evaluations/new/", self.eval_data("review"))
        self.assertContains(response, "Majority vote of 3 · claude-opus-4-6")

    def test_a_gates_own_judge_config_is_named_in_the_review(self) -> None:
        panel = {
            "type": "panel",
            "judges": [
                {"model": "anthropic/claude-opus-5-5", "effort": "high"},
                {"model": "openai/gpt-6.1-sol", "effort": "medium"},
                {"model": "openai/gpt-6-astra", "effort": "medium"},
            ],
        }
        self.make_eval("paneled", labels={}, applicability="Applies when...", gate_config=panel)
        self.make_eval("single", labels={}, applicability="Applies when...", gate_config={"type": "single", "model": "anthropic/claude-opus-5-5", "effort": "high"})
        response = self.client.post("/evaluations/new/", self.eval_data("review"))
        self.assertContains(response, "Panel of 3")
        self.assertContains(response, "Single judge · claude-opus-5-5 (high)")

    def test_an_override_gates_every_criterion_on_the_applicability_model(self) -> None:
        self.make_eval("single", labels={}, applicability="Applies when...", gate_config={"type": "single", "model": "anthropic/claude-opus-5-5"})
        response = self.client.post("/evaluations/new/", self.eval_data("review", judge_source="override"))
        self.assertContains(response, "claude-sonnet-4-6 (Anthropic)")
        self.assertNotContains(response, "claude-opus-5-5")

    def test_confirming_starts_a_configured_run_over_the_published_evals(self) -> None:
        response, delay = self.start(self.eval_data("start"))
        run = EvalRun.objects.get()
        today = timezone.localdate()
        expected = f"coach-baseline · {self.job.target.name} · {today:%b} {today.day}"
        self.assertRedirects(response, f"/runs/{run.uuid}/evals/", fetch_redirect_response=False)
        self.assertEqual(run.judge_source, "configured")
        self.assertEqual(run.name, expected)
        eval_ids = set(delay.call_args.args[2])
        self.assertEqual(eval_ids, {str(self.critical.content_id), str(self.core.content_id)})

    def test_a_taken_default_run_name_gets_a_v2_suffix(self) -> None:
        today = timezone.localdate()
        base = f"coach-baseline · {self.job.target.name} · {today:%b} {today.day}"
        EvalRun.objects.create(name=base, synthetic_job=self.job, status=JobStatus.COMPLETED)
        self.start(self.eval_data("start"))
        run = EvalRun.objects.exclude(name=base).get()
        self.assertEqual(run.name, f"{base} · v2")

    def test_filter_by_label_and_include_drafts(self) -> None:
        data = self.eval_data("start", eval_mode="label", eval_label=["priority:critical"], include_drafts="on")
        _response, delay = self.start(data)
        eval_ids = set(delay.call_args.args[2])
        self.assertEqual(eval_ids, {str(self.critical.content_id), str(self.draft.content_id)})

    def test_an_eval_removed_from_the_content_repo_is_never_offered_or_run(self) -> None:
        removed = self.make_eval("removed-eval", labels={"priority": "critical"}, status="removed")
        self.assertNotContains(self.client.get("/evaluations/new/"), f'value="{removed.uuid}"')
        _response, delay = self.start(self.eval_data("start", include_drafts="on"))
        self.assertNotIn(str(removed.content_id), delay.call_args.args[2])

    def test_the_page_offers_choosing_evals_one_by_one(self) -> None:
        response = self.client.get("/evaluations/new/")
        self.assertContains(response, 'name="eval_mode" value="pick"')
        self.assertContains(response, "Pick specific criteria")
        self.assertContains(response, f'name="evals" value="{self.core.uuid}"')

    def test_choosing_runs_only_the_ticked_evals(self) -> None:
        data = self.eval_data("start", eval_mode="pick", evals=[str(self.core.uuid)])
        _response, delay = self.start(data)
        self.assertEqual(delay.call_args.args[2], [str(self.core.content_id)])

    def test_a_ticked_draft_only_runs_with_drafts_included(self) -> None:
        picked = [str(self.core.uuid), str(self.draft.uuid)]
        _response, delay = self.start(self.eval_data("start", eval_mode="pick", evals=picked, run_name="without"))
        self.assertEqual(set(delay.call_args.args[2]), {str(self.core.content_id)})
        _response, delay = self.start(self.eval_data("start", eval_mode="pick", evals=picked, include_drafts="on", run_name="with"))
        self.assertEqual(set(delay.call_args.args[2]), {str(self.core.content_id), str(self.draft.content_id)})

    def test_choosing_nothing_is_a_form_error(self) -> None:
        response = self.client.post("/evaluations/new/", self.eval_data("review", eval_mode="pick"))
        self.assertContains(response, "Tick at least one criterion.")
        self.assertNotContains(response, "This will incur costs")

    def test_an_override_scores_every_eval_with_one_model(self) -> None:
        data = self.eval_data("start", judge_source="override", judge_model="claude-sonnet-4-6", judge_effort="low", run_name="quick look")
        self.start(data)
        run = EvalRun.objects.get(name="quick look")
        self.assertEqual(run.judge_source, "override")
        self.assertEqual(run.judges, [{"provider": "anthropic", "model_identifier": "claude-sonnet-4-6", "effort": "low"}])

    def test_batch_is_the_recommended_default_and_sync_can_be_chosen(self) -> None:
        response = self.client.get("/evaluations/new/")
        self.assertContains(response, "Batch API (recommended)")
        self.assertContains(response, 'name="judge_mode" value="batch" checked')
        self.assertContains(response, "Only choose it when you need the results right away.")
        self.start(self.eval_data("start", run_name="batched"))
        self.assertEqual(EvalRun.objects.get(name="batched").judge_mode, "batch")
        self.start(self.eval_data("start", judge_mode="sync", run_name="right away"))
        self.assertEqual(EvalRun.objects.get(name="right away").judge_mode, "sync")

    def test_the_review_compares_batch_and_sync_cost_and_warns_about_sync(self) -> None:
        response = self.client.post("/evaluations/new/", self.eval_data("review"))
        self.assertContains(response, "Batch API (recommended): every applicability check")
        self.assertContains(response, "through the Batch API, about")
        self.assertNotContains(response, "Sync costs twice as much")
        response = self.client.post("/evaluations/new/", self.eval_data("review", judge_mode="sync"))
        self.assertContains(response, "twice what the Batch API costs")
        self.assertContains(response, "Sync costs twice as much as the Batch API. Only choose it when you need the results right away.")

    def test_the_override_review_warns_that_validation_does_not_cover_it(self) -> None:
        response = self.client.post("/evaluations/new/", self.eval_data("review", judge_source="override"))
        self.assertContains(response, "Results from an override aren&#x27;t covered by them.")

    def test_an_override_needs_a_model(self) -> None:
        response = self.client.post("/evaluations/new/", self.eval_data("review", judge_source="override", judge_model=""))
        self.assertContains(response, "Name the model that judges every criterion")
        self.assertNotContains(response, "This will incur costs")

    def test_a_dataset_still_generating_cannot_be_evaluated(self) -> None:
        self.job.status = JobStatus.IN_PROGRESS
        self.job.save()
        response = self.client.post("/evaluations/new/", self.eval_data("review"))
        self.assertContains(response, "This dataset is still generating.")

    def test_labels_that_match_nothing_are_a_form_error(self) -> None:
        response = self.client.post("/evaluations/new/", self.eval_data("review", eval_mode="label", eval_label=["priority:nice_to_have"]))
        self.assertContains(response, "No published criteria match these labels.")

    def test_recent_runs_are_listed(self) -> None:
        EvalRun.objects.create(name="first look", synthetic_job=self.job, status=JobStatus.COMPLETED)
        response = self.client.get("/evaluations/new/")
        self.assertContains(response, "first look")
        self.assertContains(response, "0 criteria · 0 judgements")

    def test_a_finished_dataset_points_to_evaluating_it(self) -> None:
        response = self.client.get(f"/jobs/{self.job.uuid}/")
        self.assertContains(response, "2 finished conversations are ready to be scored against the quality criteria.")
        self.assertContains(response, f'href="/evaluations/new/?dataset={self.job.uuid}" class="cb-btn-primary"')

    def test_a_dataset_still_generating_says_evaluation_comes_later(self) -> None:
        self.job.status = JobStatus.IN_PROGRESS
        self.job.save()
        response = self.client.get(f"/jobs/{self.job.uuid}/")
        self.assertContains(response, "Once every conversation finishes")
        self.assertNotContains(response, "/evaluations/new/?dataset=")

    def test_an_evaluated_dataset_has_no_next_step(self) -> None:
        EvalRun.objects.create(name="first look", synthetic_job=self.job, status=JobStatus.COMPLETED)
        response = self.client.get(f"/jobs/{self.job.uuid}/")
        self.assertNotContains(response, "Next step")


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
        self.assertContains(response, "scored against the 1 selected criterion (2 × 1 = 2 pairs).")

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


class ToneOptionsForm(django_forms.Form):
    tone = django_forms.ChoiceField(choices=[("warm", "Warm"), ("brisk", "Brisk")], initial="warm")
    reply_words = django_forms.IntegerField(min_value=10, help_text="Words per reply.")

    def options(self) -> dict:
        return {**self.cleaned_data, "fixed": "always"}


class FormedInterface(EchoInterface):
    """An interface that brings its own options form instead of raw JSON."""

    key = "formed"
    is_default = False
    options_form = ToneOptionsForm
    created_with: list[dict] = []

    def create_target(self, payload):
        FormedInterface.created_with.append(dict(payload.options))
        return Target.objects.create(
            name=payload.name, interface=self.key, url="http://formed.invalid", status=TargetStatus.READY
        )


@override_settings(STORAGES=_TEST_STORAGES)
class InterfaceOptionsFormTests(StaffClientMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        for target, sdk in ((ANTHROPIC_SDK, anthropic_sdk_listing(("claude-sonnet-4-6", "Claude Sonnet 4.6"))),
                            (OPENROUTER_GET, openrouter_listing("anthropic/claude-sonnet-4.6"))):
            patcher = patch(target, return_value=sdk)
            patcher.start()
            self.addCleanup(patcher.stop)
        registry.register(FormedInterface)
        self.addCleanup(registry.unregister, "formed")
        FormedInterface.created_with = []

    def test_its_fields_are_shown_for_it_instead_of_url_and_json(self) -> None:
        html = self.client.get("/targets/").content.decode()
        self.assertIn('data-for="formed"', html)
        self.assertIn('name="formed-tone"', html)
        self.assertIn('name="formed-reply_words"', html)
        self.assertIn("2 options", html)

    def test_a_valid_form_creates_the_target_with_its_options(self) -> None:
        response = self.client.post(
            "/targets/", {"name": "toned", "interface": "formed", "formed-tone": "brisk", "formed-reply_words": "40"}
        )
        target = Target.objects.get(name="toned")
        self.assertRedirects(response, f"/targets/?saved={target.uuid}", fetch_redirect_response=False)
        self.assertEqual(FormedInterface.created_with, [{"tone": "brisk", "reply_words": 40, "fixed": "always"}])

    def test_an_invalid_form_shows_its_errors_and_creates_nothing(self) -> None:
        response = self.client.post(
            "/targets/", {"name": "toned", "interface": "formed", "formed-tone": "brisk", "formed-reply_words": "3"}
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Check the options of this interface.", html)
        self.assertIn("greater than or equal to 10", html)
        self.assertFalse(Target.objects.filter(name="toned").exists())
        self.assertEqual(FormedInterface.created_with, [])

    def test_another_interface_ignores_it(self) -> None:
        response = self.client.post("/targets/", {"name": "plain-echo", "interface": "echo", "url": "http://echo.invalid/"})
        target = Target.objects.get(name="plain-echo")
        self.assertRedirects(response, f"/targets/?saved={target.uuid}", fetch_redirect_response=False)
        self.assertEqual(FormedInterface.created_with, [])
