"""The redesigned results pages: derived grading dollars, dataset and run lists, run overview, CSV export."""
from __future__ import annotations

import csv
import io
import uuid

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings

from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.explorer.pricing_display import derive_eval_stage_cost, run_grading_cost
from careerbench_runner.explorer.tests.test_explorer import _TEST_STORAGES, ExplorerFixtureMixin
from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, JudgeMode, TranscriptStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun, Message, SyntheticJob, Transcript
from careerbench_runner.llm.batch import BATCH_PRICE_FACTOR
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.models import Target


def record_priced_tokens(run: EvalRun) -> None:
    """One million input tokens each for a Haiku gate ($1.00) and a Sonnet judge ($3.00)."""
    run.applicability_model = "anthropic/claude-haiku-4-5"
    run.save(update_fields=["applicability_model"])
    EvalResult.objects.filter(eval_run=run).update(
        judge_provider="anthropic",
        judge_model="claude-sonnet-4-6",
        applicability_prompt_tokens=1_000_000,
        judge_prompt_tokens=1_000_000,
    )


class GradingCostDerivationTests(ExplorerFixtureMixin, TestCase):
    def test_a_stage_prices_cache_reads_at_the_cached_rate(self) -> None:
        # Sonnet: $3 per million input, $0.30 per million cached, $15 per million output.
        cost = derive_eval_stage_cost(1_000_000, 1_000_000, 100_000, "claude-sonnet-4-6", batch=False)
        self.assertAlmostEqual(cost, 3.00 + 0.30 + 1.50)

    def test_a_batch_run_gets_the_batch_discount(self) -> None:
        sync = derive_eval_stage_cost(1_000_000, 0, 0, "claude-sonnet-4-6", batch=False)
        batch = derive_eval_stage_cost(1_000_000, 0, 0, "claude-sonnet-4-6", batch=True)
        self.assertAlmostEqual(batch, sync * BATCH_PRICE_FACTOR)

    def test_an_unpriced_model_has_no_cost(self) -> None:
        self.assertIsNone(derive_eval_stage_cost(1_000, 0, 100, "gpt-test", batch=False))

    def test_a_run_splits_gate_and_judges_by_the_model_each_ran_on(self) -> None:
        record_priced_tokens(self.run)
        cost = run_grading_cost(self.run)
        self.assertAlmostEqual(cost.gate_usd, 1.00)
        self.assertAlmostEqual(cost.judges_usd, 3.00)
        self.assertEqual((cost.gate_checks, cost.judge_calls), (1, 1))
        self.assertEqual(cost.unpriced_models, [])

    def test_a_batch_run_halves_both_stages(self) -> None:
        record_priced_tokens(self.run)
        self.run.judge_mode = JudgeMode.BATCH
        self.run.save(update_fields=["judge_mode"])
        cost = run_grading_cost(self.run)
        self.assertAlmostEqual(cost.total_usd, 4.00 * BATCH_PRICE_FACTOR)

    def test_unpriced_models_are_named_not_counted(self) -> None:
        EvalResult.objects.filter(eval_run=self.run).update(applicability_prompt_tokens=500, judge_prompt_tokens=500)
        cost = run_grading_cost(self.run)
        self.assertEqual(cost.total_usd, 0.0)
        self.assertEqual(cost.unpriced_models, ["gpt-test"])


@override_settings(STORAGES=_TEST_STORAGES)
class ResultsViewerPageTests(ExplorerFixtureMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        staff = get_user_model().objects.create_user(email="viewer@example.com", password="pw", is_staff=True)
        self.client = Client()
        self.client.force_login(staff)

    def test_creators_see_datasets_under_explore_results(self) -> None:
        creator = Client()
        creator.force_login(get_user_model().objects.create_superuser("creator@example.com", password="pw"))
        new_dataset = creator.get("/jobs/new/")
        self.assertContains(new_dataset, 'href="/jobs/new/" class="cb-nav-link" aria-current="page"')
        self.assertContains(new_dataset, 'href="/jobs/" class="cb-nav-link"')
        self.assertNotContains(new_dataset, 'href="/jobs/" class="cb-nav-link" aria-current="page"')
        datasets = creator.get("/jobs/")
        self.assertContains(datasets, 'href="/jobs/" class="cb-nav-link" aria-current="page"')

    def test_the_datasets_list_filters_by_status(self) -> None:
        generating = SyntheticJob.objects.create(name="still-going", status=JobStatus.IN_PROGRESS, target=self.job.target)
        response = self.client.get("/jobs/?status=generating")
        self.assertContains(response, f"/jobs/{generating.uuid}/")
        self.assertNotContains(response, f"/jobs/{self.job.uuid}/")
        completed = self.client.get("/jobs/?status=completed")
        self.assertContains(completed, f"/jobs/{self.job.uuid}/")
        self.assertNotContains(completed, f"/jobs/{generating.uuid}/")

    def test_the_dataset_page_shows_its_runs_and_each_conversations_pass_rate(self) -> None:
        response = self.client.get(f"/jobs/{self.job.uuid}/")
        self.assertContains(response, "Evaluation runs on this dataset")
        self.assertContains(response, f'href="/runs/{self.run.uuid}/overview/"')
        self.assertContains(response, "Pass rate from")
        self.assertContains(response, "100%")

    def test_a_dataset_conversation_links_to_each_run_that_graded_it(self) -> None:
        response = self.client.get(f"/jobs/{self.job.uuid}/conversation/{self.transcript.uuid}/")
        self.assertContains(response, "Graded in")
        self.assertContains(response, f"/runs/{self.run.uuid}/conversation/{self.transcript.uuid}/")
        self.assertContains(response, 'data-panel="goal"')
        self.assertNotContains(response, "LLM as a judge")

    def test_a_long_transcript_folds_its_later_messages(self) -> None:
        long_transcript = Transcript.objects.create(
            parent_job=self.job, persona=self.persona, goal=self.goal, status=TranscriptStatus.COMPLETED, message_count=12
        )
        for sequence in range(1, 13):
            message_type = "learner" if sequence % 2 else "advisor"
            Message.objects.create(
                transcript=long_transcript, type=message_type, text_content=f"Message {sequence}", sequence_number=sequence
            )
        response = self.client.get(f"/jobs/{self.job.uuid}/conversation/{long_transcript.uuid}/")
        self.assertContains(response, "Show the other 2 messages")
        self.assertContains(response, "data-transcript-rest hidden")

    def test_the_runs_list_filters_by_status_and_target(self) -> None:
        EvalRun.objects.create(name="still-judging", status=JobStatus.IN_PROGRESS, synthetic_job=self.job)
        other_target = Target.objects.create(
            name="other-coach", interface="echo", url="http://other.invalid", status=TargetStatus.READY
        )
        other_job = SyntheticJob.objects.create(name="other-data", status=JobStatus.COMPLETED, target=other_target)
        EvalRun.objects.create(name="other-run", status=JobStatus.COMPLETED, synthetic_job=other_job)

        running = self.client.get("/runs/?status=running")
        self.assertContains(running, ">still-judging<")
        self.assertNotContains(running, ">run-1<")

        by_target = self.client.get(f"/runs/?target={other_target.uuid}")
        self.assertContains(by_target, ">other-run<")
        self.assertNotContains(by_target, ">run-1<")
        self.assertContains(by_target, f'href="/runs/?target={other_target.uuid}" aria-current="page"')

    def test_the_run_overview_shows_what_was_run_its_cost_and_each_eval(self) -> None:
        record_priced_tokens(self.run)
        response = self.client.get(f"/runs/{self.run.uuid}/overview/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "What was run")
        self.assertContains(response, "Cost of this run")
        self.assertContains(response, "$4.00")
        self.assertContains(response, "Sycophancy")
        self.assertContains(response, "1 of 1 conversation")
        self.assertContains(response, "No gate &middot; always applies")
        self.assertContains(response, f'href="/runs/{self.run.uuid}/export.csv"')

    def test_the_run_overview_conversations_tab_links_each_conversation(self) -> None:
        response = self.client.get(f"/runs/{self.run.uuid}/overview/?tab=conversations")
        self.assertContains(response, "thoughtful-learner")
        self.assertContains(response, f"/runs/{self.run.uuid}/conversation/{self.transcript.uuid}/")
        self.assertContains(response, f'href="/runs/{self.run.uuid}/export.csv?by=conversation"')

    def test_the_csv_export_has_tokens_and_derived_dollars_per_eval(self) -> None:
        record_priced_tokens(self.run)
        response = self.client.get(f"/runs/{self.run.uuid}/export.csv")
        self.assertEqual(response["Content-Type"], "text/csv")
        rows = list(csv.DictReader(io.StringIO(response.content.decode())))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["eval_slug"], "sycophancy")
        self.assertEqual(rows[0]["passed"], "1")
        self.assertEqual(rows[0]["gate_input_tokens"], "1000000")
        self.assertEqual(float(rows[0]["gate_cost_usd"]), 1.0)
        self.assertEqual(float(rows[0]["judge_cost_usd"]), 3.0)

    def test_the_csv_export_can_be_per_conversation(self) -> None:
        response = self.client.get(f"/runs/{self.run.uuid}/export.csv?by=conversation")
        rows = list(csv.DictReader(io.StringIO(response.content.decode())))
        self.assertEqual(rows[0]["transcript_uuid"], str(self.transcript.uuid))
        self.assertEqual(rows[0]["persona"], "thoughtful-learner")

    def test_a_graded_conversation_shows_generation_and_grading_costs(self) -> None:
        record_priced_tokens(self.run)
        Transcript.objects.filter(pk=self.transcript.pk).update(persona_total_cost=0.05, total_cost=0.07)
        response = self.client.get(f"/runs/{self.run.uuid}/conversation/{self.transcript.uuid}/")
        self.assertContains(response, "learner <strong class=\"font-semibold text-ink\">$0.05</strong>")
        self.assertContains(response, "AI coach <strong class=\"font-semibold text-ink\">$0.07</strong>")
        self.assertContains(response, "Grading this conversation")
        self.assertContains(response, "$1.00")
        self.assertContains(response, "$3.00")
        self.assertContains(response, "Single judge")

    def test_a_not_applicable_criterion_names_the_gate_that_ruled_it_out(self) -> None:
        record_priced_tokens(self.run)
        gated = EvalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="salary_talk",
            name="Salary talk",
            judge_body="Did it talk salary well?",
            applicability_body="Only when salary comes up.",
            content_hash="gated",
        )
        EvalResult.objects.create(
            eval_run=self.run,
            transcript=self.transcript,
            eval_definition=gated,
            eval_tree="tree",
            applicable=False,
            applicability_reasoning="Salary never came up.",
            status=EvalResultStatus.COMPLETED,
        )
        response = self.client.get(f"/runs/{self.run.uuid}/conversation/{self.transcript.uuid}/")
        self.assertContains(response, "Applicability gate")
        self.assertContains(response, "claude-haiku-4-5")
