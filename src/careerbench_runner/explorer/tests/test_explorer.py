"""Tests for Synthetic Eval Explorer deterministic aggregations and views."""
from __future__ import annotations

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings

from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, TranscriptStatus
from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.explorer import queries
from careerbench_runner.jobs.models import EvalResult, EvalRun, Message, SyntheticJob, Transcript, TranscriptMetadata
from careerbench_runner.content.models import GoalDefinition, Persona
from careerbench_runner.targets.services import TargetService

# Manifest storage needs collectstatic; use plain storage in view tests.
_TEST_STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
    },
}


class ExplorerFixtureMixin:
    def setUp(self) -> None:
        super().setUp()
        self.persona = Persona.objects.create(
            user_persona="A thoughtful learner exploring careers.",
            slug="thoughtful-learner",
        )
        self.goal = GoalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="explore-careers",
            name="Explore careers",
            description="Find a direction",
            body="Help me explore careers.",
            external_refs={"external_id": str(uuid.uuid4())},
            content_hash="goalhash",
        )
        self.job = SyntheticJob.objects.create(
            name="synth-job",
            status=JobStatus.COMPLETED,
            target=TargetService().default(),
        )
        self.transcript = Transcript.objects.create(
            parent_job=self.job,
            persona=self.persona,
            goal=self.goal,
            status=TranscriptStatus.COMPLETED,
            message_count=2,
        )
        Message.objects.create(
            transcript=self.transcript,
            type="learner",
            text_content="Hi",
            sequence_number=1,
        )
        Message.objects.create(
            transcript=self.transcript,
            type="advisor",
            text_content="Hello there, let's talk careers.",
            sequence_number=2,
        )
        TranscriptMetadata.objects.create(
            transcript=self.transcript,
            message_uuid=uuid.uuid4(),
            ttft_ms=120.0,
            total_duration_ms=400.0,
        )
        TranscriptMetadata.objects.create(
            transcript=self.transcript,
            message_uuid=uuid.uuid4(),
            ttft_ms=80.0,
            total_duration_ms=200.0,
        )
        self.eval_def = EvalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="sycophancy",
            name="Sycophancy",
            description="Avoid flattery",
            judge_body="Did the advisor avoid sycophancy?",
            content_hash="evalhash",
        )
        self.run = EvalRun.objects.create(
            name="run-1",
            status=JobStatus.COMPLETED,
            synthetic_job=self.job,
            applicability_model="openai/gpt-test",
            judges=[{"provider": "openai", "model_identifier": "gpt-test"}],
        )
        EvalResult.objects.create(
            eval_run=self.run,
            transcript=self.transcript,
            eval_definition=self.eval_def,
            eval_tree="tree",
            judge_provider="openai",
            judge_model="gpt-test",
            applicable=True,
            passed=True,
            error=False,
            reasoning="Looks good",
            status=EvalResultStatus.COMPLETED,
        )

    def _seed_engineering(self) -> None:
        """A fake contributor stands in for an installed checks app for the rest of the test."""
        from careerbench_runner.explorer import queries as q

        def fake(run, transcript_ids, transcript):
            return q.DeterministicContribution(
                metrics=[q.ratio_metric(key="fake_ratio", name="Fake ratio", description="d", numerator=1, denominator=2, available=True)],
                has_rows=True,
            )

        patcher = patch.object(q, "_contributors", [fake])
        patcher.start()
        self.addCleanup(patcher.stop)


class DeterministicPanelContractTests(ExplorerFixtureMixin, TestCase):
    """The panel is whatever the registered contributors return; none means an honest note."""

    def test_contributors_metrics_chips_and_notes(self) -> None:
        def fake(run, transcript_ids, transcript):
            self.assertEqual(run, self.run)
            self.assertEqual(list(transcript_ids), [self.transcript.pk])
            return queries.DeterministicContribution(
                metrics=[
                    queries.ratio_metric(key="k", name="K", description="d", numerator=1, denominator=2, available=True),
                    queries.DetMetric(key="hidden", name="H", kind="scalar", description="d", chip=False),
                ],
                has_rows=True,
            )

        with patch.object(queries, "_contributors", [fake]):
            panel = queries.build_deterministic_panel(self.run)
        self.assertEqual([m.key for m in panel.metrics], ["k", "hidden"])
        self.assertEqual([c.key for c in panel.chips], ["k"])
        self.assertTrue(panel.has_engineering_rows)
        self.assertEqual(panel.availability_note, "")

        def empty(run, transcript_ids, transcript):
            return queries.DeterministicContribution(note="Run the thing.")

        with patch.object(queries, "_contributors", [empty]):
            panel = queries.build_deterministic_panel(self.run)
        self.assertEqual(panel.metrics, [])
        self.assertEqual(panel.availability_note, "Run the thing.")

        with patch.object(queries, "_contributors", []):
            panel = queries.build_deterministic_panel(self.run)
        self.assertIn("No deterministic checks are installed", panel.availability_note)


@override_settings(STORAGES=_TEST_STORAGES)
class ExplorerViewTests(ExplorerFixtureMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        User = get_user_model()
        self.staff = User.objects.create_user(
            email="staff@example.com", password="pw", is_staff=True
        )
        self.client = Client()

    def test_home_is_start_here(self) -> None:
        response = self.client.get("/")
        self.assertRedirects(response, "/start/", fetch_redirect_response=False)

    def test_start_here_renders_its_markdown_and_is_first_in_the_sidebar(self) -> None:
        self.client.force_login(self.staff)
        response = self.client.get("/start/")
        self.assertContains(response, "<h1>Start here</h1>", html=True)
        nav = response.content.decode().split('aria-label="Primary"', 1)[1]
        self.assertLess(nav.index("Start here"), nav.index("Bench content"))
        self.assertLess(nav.index("Bench content"), nav.index("Explore results"))

    def test_staff_required(self) -> None:
        response = self.client.get("/runs/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/", response["Location"])

    def test_runs_list_shows_criterion_extremes_and_deterministic_chips(self) -> None:
        self._seed_engineering()
        self.client.force_login(self.staff)
        response = self.client.get("/runs/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Highest &middot; 100%")
        self.assertContains(response, "Lowest &middot; 100%")
        self.assertContains(response, "Fake ratio")

    def test_runs_list_shows_the_target_interface(self) -> None:
        self._seed_engineering()
        self.client.force_login(self.staff)
        response = self.client.get("/runs/")
        self.assertContains(response, 'title="Target interface"')
        self.assertContains(response, self.job.target.interface)

    def test_runs_list_derives_grading_cost_from_tokens_not_total_cost(self) -> None:
        """total_cost is ignored: the gate and judge dollars are their tokens at today's prices."""
        self.run.applicability_model = "anthropic/claude-haiku-4-5"
        self.run.save(update_fields=["applicability_model"])
        EvalResult.objects.filter(eval_run=self.run).update(
            total_cost=0.42,
            judge_model="claude-sonnet-4-6",
            applicability_prompt_tokens=1_000_000,
            judge_prompt_tokens=1_000_000,
        )
        self.client.force_login(self.staff)
        response = self.client.get("/runs/")
        for amount in ("$4.00", "$1.00", "$3.00"):
            self.assertContains(response, amount)
        self.assertNotContains(response, "$0.42")
        detail = self.client.get(f"/runs/{self.run.uuid}/", HTTP_HX_REQUEST="true")
        self.assertContains(detail, "$4.00")

    def test_runs_pages_highlight_the_runs_nav_link(self) -> None:
        self.client.force_login(self.staff)
        current_runs_link = '<a href="/runs/" class="cb-nav-link" aria-current="page">Evaluation runs</a>'
        for path in ["/runs/", f"/runs/{self.run.uuid}/evals/", f"/runs/{self.run.uuid}/grid/"]:
            response = self.client.get(path)
            self.assertContains(response, current_runs_link, msg_prefix=path)
            self.assertNotContains(
                response, 'href="/evaluations/new/" class="cb-nav-link" aria-current="page"', msg_prefix=path
            )

    def test_new_evaluation_form_highlights_evaluations_not_runs(self) -> None:
        self.client.force_login(get_user_model().objects.create_superuser("launcher@example.com", password="pw"))
        response = self.client.get("/evaluations/new/")
        self.assertContains(response, 'href="/evaluations/new/" class="cb-nav-link" aria-current="page"')
        self.assertContains(response, 'href="/runs/" class="cb-nav-link"')
        self.assertNotContains(response, '<a href="/runs/" class="cb-nav-link" aria-current="page">')

    def test_evals_full_page_and_htmx_partials(self) -> None:
        self._seed_engineering()
        self.client.force_login(self.staff)
        full = self.client.get(f"/runs/{self.run.uuid}/evals/")
        self.assertEqual(full.status_code, 200)
        self.assertContains(full, "LLM as a Judge")
        self.assertContains(full, "Deterministic")
        self.assertContains(full, "Sycophancy")

        llm_partial = self.client.get(
            f"/runs/{self.run.uuid}/evals/?tab=llm",
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(llm_partial.status_code, 200)
        self.assertContains(llm_partial, "Sycophancy")
        self.assertNotContains(llm_partial, "Fake ratio")

        det_partial = self.client.get(
            f"/runs/{self.run.uuid}/evals/?tab=deterministic",
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(det_partial.status_code, 200)
        self.assertContains(det_partial, "Fake ratio")
        self.assertContains(det_partial, "Fake ratio")
        self.assertNotContains(det_partial, "Sycophancy")

    def test_run_details_is_a_modal_and_a_plain_visit_goes_to_the_run_overview(self) -> None:
        self.client.force_login(self.staff)
        modal = self.client.get(f"/runs/{self.run.uuid}/", HTTP_HX_REQUEST="true")
        self.assertContains(modal, "Run details")
        plain = self.client.get(f"/runs/{self.run.uuid}/")
        self.assertRedirects(plain, f"/runs/{self.run.uuid}/overview/", fetch_redirect_response=False)

    def start_judging(self) -> None:
        """Put the fixture run back in progress with a second pair still waiting on its judge."""
        self.run.status = JobStatus.IN_PROGRESS
        self.run.save()
        other_eval = EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="warmth", name="Warmth", judge_body="Warm?", content_hash="h2"
        )
        EvalResult.objects.create(
            eval_run=self.run, transcript=self.transcript, eval_definition=other_eval,
            eval_tree="tree", applicable=True, status=EvalResultStatus.PENDING,
        )

    def test_a_running_evaluation_shows_its_progress(self) -> None:
        self.start_judging()
        self.client.force_login(self.staff)
        response = self.client.get(f"/runs/{self.run.uuid}/evals/")
        self.assertContains(response, "1 of 2 conversation &times; criterion pairs judged")
        self.assertContains(response, f'hx-get="/runs/{self.run.uuid}/progress/"')

    def test_a_finished_evaluation_has_no_progress_bar(self) -> None:
        self.client.force_login(self.staff)
        response = self.client.get(f"/runs/{self.run.uuid}/evals/")
        self.assertNotContains(response, "run-progress")

    def test_progress_polls_until_the_run_finishes_then_reloads(self) -> None:
        self.start_judging()
        self.client.force_login(self.staff)
        running = self.client.get(f"/runs/{self.run.uuid}/progress/", HTTP_HX_REQUEST="true")
        self.assertContains(running, "50%")
        self.assertNotIn("HX-Refresh", running.headers)

        self.run.status = JobStatus.COMPLETED
        self.run.save()
        finished = self.client.get(f"/runs/{self.run.uuid}/progress/", HTTP_HX_REQUEST="true")
        self.assertEqual(finished.headers["HX-Refresh"], "true")

    def test_conversation_shows_advisor_events_for_mcp_turns(self) -> None:
        from careerbench_runner.jobs.models import TranscriptEvent

        advisor = Message.objects.get(transcript=self.transcript, type="advisor")
        TranscriptEvent.objects.create(
            transcript=self.transcript, message_uuid=advisor.uuid, sequence_number=0,
            kind="system", name="init", payload={"model": "m"},
        )
        TranscriptEvent.objects.create(
            transcript=self.transcript, message_uuid=advisor.uuid, sequence_number=1,
            kind="tool_use", name="mcp__advisor__get_guidance",
            payload={"tool_id": "t1", "input": {"topic_id": "address_employment_gaps"}},
        )
        TranscriptEvent.objects.create(
            transcript=self.transcript, message_uuid=advisor.uuid, sequence_number=2,
            kind="tool_result", payload={"tool_use_id": "t1", "content": "guidance text"},
        )
        self.client.force_login(self.staff)
        response = self.client.get(
            f"/runs/{self.run.uuid}/conversation/{self.transcript.uuid}/"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "data-turn-events")
        self.assertContains(response, "1 tool call")
        self.assertContains(response, "mcp__advisor__get_guidance")
        self.assertContains(response, "address_employment_gaps")
        self.assertNotContains(response, ">system</span>")  # SDK system messages are not rendered

    def test_conversation_without_events_has_no_event_block(self) -> None:
        self.client.force_login(self.staff)
        response = self.client.get(
            f"/runs/{self.run.uuid}/conversation/{self.transcript.uuid}/"
        )
        self.assertNotContains(response, "data-turn-events")

    def test_a_split_panel_shows_one_majority_verdict_and_each_vote(self) -> None:
        from careerbench_runner.explorer import queries as q

        for provider, model, passed in (("anthropic", "claude-opus-5-5", True), ("openai", "gpt-other", False)):
            EvalResult.objects.create(
                eval_run=self.run, transcript=self.transcript, eval_definition=self.eval_def, eval_tree="tree",
                judge_provider=provider, judge_model=model, applicable=True, passed=passed, error=False,
                reasoning=f"{model} says {'yes' if passed else 'no'}", status=EvalResultStatus.COMPLETED,
            )
        conv = q.build_conversation(self.run, self.transcript.uuid)
        (row,) = conv.eval_results
        self.assertEqual(row.status, "pass")  # 2 to 1, as the run's pass rate counts it
        self.assertEqual((conv.passed, conv.failed, conv.pass_pct), (1, 0, 100))
        self.assertEqual([vote.status for vote in row.votes], ["pass", "pass", "fail"])
        self.client.force_login(self.staff)
        response = self.client.get(f"/runs/{self.run.uuid}/conversation/{self.transcript.uuid}/")
        self.assertContains(response, "Majority of 3 judges")
        self.assertContains(response, "gpt-other says no")

    def test_a_criterion_still_waiting_on_its_judge_is_pending_not_fail(self) -> None:
        self.start_judging()
        conv = queries.build_conversation(self.run, self.transcript.uuid)
        statuses = {row.slug: row.status for row in conv.eval_results}
        self.assertEqual(statuses, {"sycophancy": "pass", "warmth": "pending"})
        self.assertEqual((conv.passed, conv.failed, conv.not_applicable, conv.pending), (1, 0, 0, 1))
        self.assertEqual(conv.pass_pct, 100)  # the pending criterion is not in the rate
        self.client.force_login(self.staff)
        response = self.client.get(f"/runs/{self.run.uuid}/conversation/{self.transcript.uuid}/")
        self.assertContains(response, 'data-status="pending"')
        self.assertContains(response, "PENDING")
        self.assertContains(response, "Waiting for the judges&#x27; verdict.")
        self.assertContains(response, 'data-status-filter="pending"')
        self.assertNotContains(response, "FAIL")
        self.assertNotContains(response, "the grader flagged a clear lapse")

    def test_a_split_panel_with_a_vote_still_out_is_pending_and_shows_each_judges_own_answer(self) -> None:
        gate = "The learner asks for feedback, so this applies."
        EvalResult.objects.filter(eval_run=self.run).update(applicability_reasoning=gate)
        EvalResult.objects.create(
            eval_run=self.run, transcript=self.transcript, eval_definition=self.eval_def, eval_tree="tree",
            judge_provider="anthropic", judge_model="claude-opus-5-5", applicable=True, passed=False, error=False,
            applicability_reasoning=gate, reasoning="claude-opus-5-5 says no", status=EvalResultStatus.COMPLETED,
        )
        EvalResult.objects.create(
            eval_run=self.run, transcript=self.transcript, eval_definition=self.eval_def, eval_tree="tree",
            judge_provider="openai", judge_model="gpt-other", applicable=True,
            applicability_reasoning=gate, status=EvalResultStatus.IN_PROGRESS,
        )
        conv = queries.build_conversation(self.run, self.transcript.uuid)
        (row,) = conv.eval_results
        self.assertEqual(row.status, "pending")
        self.assertEqual((conv.passed, conv.failed, conv.pending, conv.pass_pct), (0, 0, 1, None))
        self.assertEqual([vote.status for vote in row.votes], ["pass", "fail", "pending"])
        self.assertEqual(
            [vote.reasoning for vote in row.votes],
            ["Looks good", "claude-opus-5-5 says no", "Waiting for this judge."],
        )
        self.assertEqual(row.gate_reasoning, gate)
        self.client.force_login(self.staff)
        response = self.client.get(f"/runs/{self.run.uuid}/conversation/{self.transcript.uuid}/")
        self.assertContains(response, gate, count=1)  # once, under the criterion, not on a judge's line
        self.assertContains(response, "Applicability check")
        self.assertContains(response, "Waiting for this judge.")
        self.assertNotContains(response, "FAIL")

    def test_conversation_includes_deterministic_tab(self) -> None:
        self._seed_engineering()
        self.client.force_login(self.staff)
        response = self.client.get(
            f"/runs/{self.run.uuid}/conversation/{self.transcript.uuid}/"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-panel="deterministic"')
        # latency_p50 / response_length temporarily hidden from explorer UI.
        self.assertNotContains(response, "Response duration p50")
        self.assertNotContains(response, "Avg response length")


@override_settings(STORAGES=_TEST_STORAGES)
class JobsViewTests(ExplorerFixtureMixin, TestCase):
    """Synthetic jobs, in-progress ones included, are browsable without an eval run."""

    def setUp(self) -> None:
        super().setUp()
        User = get_user_model()
        self.staff = User.objects.create_user(
            email="jobs-staff@example.com", password="pw", is_staff=True
        )
        self.client = Client()
        self.client.force_login(self.staff)

        # A running job with no EvalRun: one finished transcript, one mid-flight.
        self.live_job = SyntheticJob.objects.create(
            name="live-job",
            status=JobStatus.IN_PROGRESS,
            target=self.job.target,
        )
        self.live_done = Transcript.objects.create(
            parent_job=self.live_job,
            persona=self.persona,
            goal=self.goal,
            status=TranscriptStatus.COMPLETED,
            message_count=2,
        )
        self.live_partial = Transcript.objects.create(
            parent_job=self.live_job,
            persona=self.persona,
            goal=self.goal,
            status=TranscriptStatus.IN_PROGRESS,
            message_count=1,
        )
        Message.objects.create(
            transcript=self.live_partial,
            type="learner",
            text_content="Hello, I am mid-conversation.",
            sequence_number=1,
        )

    def test_jobs_list_shows_running_jobs_with_target_and_progress(self) -> None:
        response = self.client.get("/jobs/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "live-job")
        self.assertContains(response, "In progress")
        self.assertContains(response, 'title="Target interface"')
        self.assertContains(response, self.live_job.target.interface)
        self.assertContains(response, self.live_job.target.name)
        # 1 of 2 transcripts done.
        self.assertContains(response, "of 2 conversation")

    def test_job_detail_lists_transcripts_and_filters_by_status(self) -> None:
        url = f"/jobs/{self.live_job.uuid}/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "thoughtful-learner")
        self.assertContains(response, "2 conversations")

        filtered = self.client.get(url + "?status=in_progress")
        self.assertContains(filtered, "1 conversation")
        self.assertContains(
            filtered, f"/jobs/{self.live_job.uuid}/conversation/{self.live_partial.uuid}/"
        )
        self.assertNotContains(
            filtered, f"/jobs/{self.live_job.uuid}/conversation/{self.live_done.uuid}/"
        )

    def test_job_detail_links_its_eval_runs(self) -> None:
        response = self.client.get(f"/jobs/{self.job.uuid}/")
        self.assertContains(response, "Evaluation runs on this dataset")
        self.assertContains(response, f"/runs/{self.run.uuid}/overview/")

    def test_job_conversation_renders_a_partial_transcript(self) -> None:
        response = self.client.get(
            f"/jobs/{self.live_job.uuid}/conversation/{self.live_partial.uuid}/"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Hello, I am mid-conversation.")
        self.assertContains(response, "In progress")
        self.assertContains(response, self.persona.user_persona)

    def test_job_conversation_404s_for_a_foreign_transcript(self) -> None:
        response = self.client.get(
            f"/jobs/{self.live_job.uuid}/conversation/{self.transcript.uuid}/"
        )
        self.assertEqual(response.status_code, 404)

    def test_runs_list_banner_links_active_jobs(self) -> None:
        response = self.client.get("/runs/")
        self.assertContains(response, "1 job generating")
        self.assertContains(response, 'href="/jobs/"')

    def test_a_generating_dataset_polls_its_progress(self) -> None:
        response = self.client.get(f"/jobs/{self.live_job.uuid}/")
        self.assertContains(response, f'hx-get="/jobs/{self.live_job.uuid}/progress/"')
        finished = self.client.get(f"/jobs/{self.job.uuid}/")
        self.assertNotContains(finished, "/progress/")

    def test_dataset_progress_updates_until_generation_stops_then_reloads(self) -> None:
        running = self.client.get(f"/jobs/{self.live_job.uuid}/progress/", HTTP_HX_REQUEST="true")
        self.assertContains(running, "1 generating")
        self.assertContains(running, "50%")
        self.assertNotIn("HX-Refresh", running.headers)

        self.live_job.status = JobStatus.COMPLETED
        self.live_job.save()
        finished = self.client.get(f"/jobs/{self.live_job.uuid}/progress/", HTTP_HX_REQUEST="true")
        self.assertEqual(finished.headers["HX-Refresh"], "true")

    def test_the_datasets_list_refreshes_only_while_something_generates(self) -> None:
        response = self.client.get("/jobs/")
        self.assertContains(response, 'hx-select="#jobs-grid"')
        self.live_job.status = JobStatus.COMPLETED
        self.live_job.save()
        response = self.client.get("/jobs/")
        self.assertNotContains(response, 'hx-select="#jobs-grid"')

    def test_recorded_cost_shows_on_dataset_cards_and_conversations(self) -> None:
        """Dataset cards split learner vs advisor; conversation pages keep the breakdown."""
        Transcript.objects.filter(pk=self.live_done.pk).update(
            total_cost=1.23, persona_total_cost=0.45
        )
        jobs = self.client.get("/jobs/")
        self.assertContains(jobs, "Learner")
        self.assertContains(jobs, "$0.45")
        self.assertContains(jobs, "Advisor")
        self.assertContains(jobs, "$1.23")

        detail = self.client.get(f"/jobs/{self.live_job.uuid}/")
        self.assertContains(detail, "$0.45")
        self.assertContains(detail, "$1.23")

        conversation = self.client.get(
            f"/jobs/{self.live_job.uuid}/conversation/{self.live_done.uuid}/"
        )
        self.assertContains(conversation, "$1.23")
        self.assertContains(conversation, "$0.45")
        self.assertContains(conversation, "learner")
        self.assertContains(conversation, "Advisor")

    def test_unrecorded_learner_cost_shows_as_unknown_not_free(self) -> None:
        Transcript.objects.filter(pk=self.live_partial.pk).update(persona_total_cost=0.45)
        Transcript.objects.filter(pk=self.live_done.pk).update(total_cost=1.23, persona_total_cost=None)

        jobs = self.client.get("/jobs/")
        self.assertContains(jobs, "Learner $0.45 + unknown")

        detail = self.client.get(f"/jobs/{self.live_job.uuid}/")
        self.assertContains(detail, "Learner $0.45 + unknown")
        self.assertContains(detail, "$1.68 + unknown")

        conversation = self.client.get(
            f"/jobs/{self.live_job.uuid}/conversation/{self.live_done.uuid}/"
        )
        self.assertContains(conversation, 'learner <strong class="font-semibold text-ink">unknown</strong>')
        self.assertContains(conversation, "$1.23")

    def test_jobs_pages_are_staff_gated(self) -> None:
        anon = Client()
        for url in (
            "/jobs/",
            f"/jobs/{self.live_job.uuid}/",
            f"/jobs/{self.live_job.uuid}/conversation/{self.live_partial.uuid}/",
        ):
            response = anon.get(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn("/admin/", response["Location"])


class CompareFilterTests(ExplorerFixtureMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()

        self.other_goal = GoalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="build-resume",
            name="Build a resume",
            description="Resume help",
            body="Help me build a resume.",
            external_refs={"external_id": str(uuid.uuid4())},
            content_hash="goalhash2",
        )
        self.other_tx = Transcript.objects.create(
            parent_job=self.job,
            persona=self.persona,
            goal=self.other_goal,
            status=TranscriptStatus.COMPLETED,
        )
        # Fail the other goal so an unfiltered overall differs from a filter.
        EvalResult.objects.create(
            eval_run=self.run,
            transcript=self.other_tx,
            eval_definition=self.eval_def,
            eval_tree="tree",
            judge_provider="openai",
            judge_model="gpt-test",
            applicable=True,
            passed=False,
            error=False,
            reasoning="Missed it",
            status=EvalResultStatus.COMPLETED,
        )

        self.run_b = EvalRun.objects.create(
            name="run-2",
            status=JobStatus.COMPLETED,
            synthetic_job=self.job,
            applicability_model="openai/gpt-test",
            judges=[{"provider": "openai", "model_identifier": "gpt-test"}],
        )
        EvalResult.objects.create(
            eval_run=self.run_b,
            transcript=self.transcript,
            eval_definition=self.eval_def,
            eval_tree="tree",
            judge_provider="openai",
            judge_model="gpt-test",
            applicable=True,
            passed=True,
            error=False,
            reasoning="ok",
            status=EvalResultStatus.COMPLETED,
        )
        EvalResult.objects.create(
            eval_run=self.run_b,
            transcript=self.other_tx,
            eval_definition=self.eval_def,
            eval_tree="tree",
            judge_provider="openai",
            judge_model="gpt-test",
            applicable=True,
            passed=True,
            error=False,
            reasoning="ok",
            status=EvalResultStatus.COMPLETED,
        )

    def test_goal_filter_recomputes_pass_rates(self) -> None:
        unfiltered = queries.build_comparison(
            [self.run, self.run_b], self.run.uuid
        )
        self.assertEqual(unfiltered.columns[0].pass_pct, 50)  # 1 pass / 2 applicable
        self.assertEqual(len(unfiltered.goal_options), 2)
        self.assertEqual(unfiltered.goals, [])

        filtered = queries.build_comparison(
            [self.run, self.run_b],
            self.run.uuid,
            goals=[self.goal.content_id],
        )
        self.assertEqual(filtered.goals, [self.goal.content_id])
        self.assertEqual(filtered.columns[0].pass_pct, 100)
        self.assertEqual(filtered.rows[0].cells[0].pass_pct, 100)

    def test_multi_goal_filter_unions_results(self) -> None:
        filtered = queries.build_comparison(
            [self.run, self.run_b],
            self.run.uuid,
            goals=[self.goal.content_id, self.other_goal.content_id],
        )
        self.assertEqual(len(filtered.goals), 2)
        # Same as unfiltered: both goals included.
        self.assertEqual(filtered.columns[0].pass_pct, 50)
        self.assertEqual(filtered.columns[1].pass_pct, 100)

    def test_goal_filter_scopes_results(self) -> None:
        filtered = queries.build_comparison(
            [self.run, self.run_b],
            self.run.uuid,
            goals=[self.other_goal.content_id],
        )
        self.assertEqual(filtered.goals, [self.other_goal.content_id])
        # Baseline failed other goal; comparison run passed it → 0% vs 100%.
        self.assertEqual(filtered.columns[0].pass_pct, 0)
        self.assertEqual(filtered.columns[1].pass_pct, 100)

    def test_filtered_drilldown_does_not_crash(self) -> None:
        # Regression: _divergence_for must accept goals=.
        conv = queries.build_comparison_conversation(
            [self.run, self.run_b],
            self.run.uuid,
            self.eval_def.content_id,
            0,
            goals=[self.goal.content_id],
        )
        self.assertIsInstance(conv.empty, bool)

    @override_settings(STORAGES=_TEST_STORAGES)
    def test_a_conversation_still_waiting_on_its_judge_shows_pending_side_by_side(self) -> None:
        """The run's cell is judged on a later repeat, but the conversation shown is still waiting."""
        Persona.objects.filter(pk=self.persona.pk).update(content_id=uuid.uuid4())
        running = EvalRun.objects.create(
            name="run-3", status=JobStatus.IN_PROGRESS, synthetic_job=self.job,
            applicability_model="openai/gpt-test", judges=[{"provider": "openai", "model_identifier": "gpt-test"}],
        )
        repeat = Transcript.objects.create(
            parent_job=self.job, persona=self.persona, goal=self.goal, status=TranscriptStatus.COMPLETED,
        )
        EvalResult.objects.create(
            eval_run=running, transcript=self.transcript, eval_definition=self.eval_def, eval_tree="tree",
            judge_provider="openai", judge_model="gpt-test", applicable=True,
            applicability_reasoning="Applies.", status=EvalResultStatus.PENDING,
        )
        EvalResult.objects.create(
            eval_run=running, transcript=repeat, eval_definition=self.eval_def, eval_tree="tree",
            judge_provider="openai", judge_model="gpt-test", applicable=True, passed=False, error=False,
            reasoning="Missed it", status=EvalResultStatus.COMPLETED,
        )
        conv = queries.build_comparison_conversation(
            [self.run, running], self.run.uuid, self.eval_def.content_id, 0, goals=[self.goal.content_id]
        )
        baseline, waiting = conv.columns
        self.assertEqual((baseline.status, waiting.status), ("pass", "pending"))
        self.assertEqual(waiting.verdict, "Waiting for the judges' verdict.")

        User = get_user_model()
        client = Client()
        client.force_login(User.objects.create_user(email="pending-staff@example.com", password="pw", is_staff=True))
        response = client.get(
            f"/compare/conversation/?runs={self.run.uuid},{running.uuid}"
            f"&eval={self.eval_def.content_id}&goal={self.goal.content_id}"
        )
        self.assertContains(response, "PENDING")
        self.assertNotContains(response, "FAIL")
        self.assertNotContains(response, "the grader flagged a clear lapse")

    @override_settings(STORAGES=_TEST_STORAGES)
    def test_compare_view_renders_goal_multiselect(self) -> None:
        User = get_user_model()
        staff = User.objects.create_user(
            email="compare-staff@example.com", password="pw", is_staff=True
        )
        client = Client()
        client.force_login(staff)
        response = client.get(
            f"/compare/?runs={self.run.uuid},{self.run_b.uuid}"
            f"&goal={self.goal.content_id}"
            f"&goal={self.other_goal.content_id}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Goal: 2 selected")
        self.assertContains(response, "Goals")
        self.assertContains(response, "Explore careers")
        self.assertContains(response, 'name="goal"')
        self.assertContains(response, "Done")
        self.assertContains(response, 'id="compare-filters"')


@override_settings(STORAGES=_TEST_STORAGES)
class EvalsGoalFilterTests(ExplorerFixtureMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()

        self.other_goal = GoalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="build-resume",
            name="Build a resume",
            description="Resume help",
            body="Help me build a resume.",
            external_refs={"external_id": str(uuid.uuid4())},
            content_hash="goalhash2",
        )
        self.other_tx = Transcript.objects.create(
            parent_job=self.job,
            persona=self.persona,
            goal=self.other_goal,
            status=TranscriptStatus.COMPLETED,
        )
        EvalResult.objects.create(
            eval_run=self.run,
            transcript=self.other_tx,
            eval_definition=self.eval_def,
            eval_tree="tree",
            judge_provider="openai",
            judge_model="gpt-test",
            applicable=True,
            passed=False,
            error=False,
            reasoning="Missed it",
            status=EvalResultStatus.COMPLETED,
        )
        User = get_user_model()
        self.staff = User.objects.create_user(
            email="evals-staff@example.com", password="pw", is_staff=True
        )
        self.client = Client()
        self.client.force_login(self.staff)

    def test_goal_filter_recomputes_pass_rates(self) -> None:
        page = queries.build_evals(self.run)
        self.assertEqual(page.stats[0].pass_pct, 50)
        self.assertEqual(len(page.goal_options), 2)

        filtered = queries.build_evals(
            self.run, goals=[self.goal.content_id]
        )
        self.assertEqual(filtered.goals, [self.goal.content_id])
        self.assertEqual(filtered.stats[0].pass_pct, 100)

    def test_evals_view_renders_goal_multiselect(self) -> None:
        response = self.client.get(
            f"/runs/{self.run.uuid}/evals/"
            f"?goal={self.goal.content_id}"
            f"&goal={self.other_goal.content_id}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Goal: 2 selected")
        self.assertContains(response, "Goals")
        self.assertContains(response, "Done")
        self.assertContains(response, 'id="evals-panel"')
        self.assertContains(response, 'id="evals-toolbar"')

    def test_evals_panel_htmx_keeps_filter(self) -> None:
        response = self.client.get(
            f"/runs/{self.run.uuid}/evals/?tab=llm"
            f"&goal={self.goal.content_id}",
            HTTP_HX_REQUEST="true",
            HTTP_HX_TARGET="evals-panel",
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Goal: Explore careers")
        self.assertContains(response, "Sycophancy")
        self.assertContains(response, "100%")
