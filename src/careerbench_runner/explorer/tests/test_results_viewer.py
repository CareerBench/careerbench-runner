"""The redesigned results pages: derived grading dollars, pass rates per run, list filters, CSV export."""
from __future__ import annotations

import csv
import io
import uuid
from unittest.mock import AsyncMock, patch

from django.contrib.auth import get_user_model
from django.db.models import Sum
from django.http import QueryDict
from django.test import Client, TestCase, override_settings

from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.evals.schemas import ApplicabilityVerdict, JudgeVerdict
from careerbench_runner.evals.services import EvalPairExecutor, EvalRunBuilder
from careerbench_runner.evals.tests.test_gates import PANEL_GATE, GateRunFixture
from careerbench_runner.explorer import queries
from careerbench_runner.explorer.pricing_display import run_grading_cost
from careerbench_runner.explorer.list_filters import build_datasets_page, build_runs_page
from careerbench_runner.explorer.tests.test_explorer import _TEST_STORAGES, ExplorerFixtureMixin
from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, JudgeMode, TranscriptStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun, Message, SyntheticJob, Transcript
from careerbench_runner.llm.batch import BATCH_PRICE_FACTOR
from careerbench_runner.llm.usage import LLMUsage
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.models import Target

ONE_MILLION = 1_000_000

# Per million input tokens: Haiku $1.00 (cached $0.10), Sonnet $3.00, Opus 5.5 $4.00.
JUDGE_PANEL = {
    "type": "panel",
    "judges": [
        {"model": "anthropic/claude-sonnet-4-6"},
        {"model": "anthropic/claude-haiku-4-5"},
        {"model": "anthropic/claude-opus-5-5"},
    ],
}


def record_priced_tokens(run: EvalRun) -> None:
    """One million input tokens each for a Haiku gate ($1.00) and a Sonnet judge ($3.00)."""
    run.applicability_model = "anthropic/claude-haiku-4-5"
    run.save(update_fields=["applicability_model"])
    EvalResult.objects.filter(eval_run=run).update(
        judge_provider="anthropic",
        judge_model="claude-sonnet-4-6",
        applicability_prompt_tokens=ONE_MILLION,
        judge_prompt_tokens=ONE_MILLION,
    )


def add_graded_run(
    job: SyntheticJob,
    transcript: Transcript,
    eval_definition: EvalDefinition,
    *,
    name: str,
    passed: bool,
    status: str = JobStatus.COMPLETED,
) -> EvalRun:
    run = EvalRun.objects.create(name=name, status=status, synthetic_job=job)
    EvalResult.objects.create(
        eval_run=run,
        transcript=transcript,
        eval_definition=eval_definition,
        eval_tree="tree",
        judge_provider="openai",
        judge_model="gpt-test",
        applicable=True,
        passed=passed,
        error=False,
        status=EvalResultStatus.COMPLETED,
    )
    return run


class GradingCostDerivationTests(ExplorerFixtureMixin, TestCase):
    def test_recorded_gate_dollars_are_used_as_is(self) -> None:
        record_priced_tokens(self.run)
        EvalResult.objects.filter(eval_run=self.run).update(applicability_cost=7.00)
        self.assertAlmostEqual(run_grading_cost(self.run).gate_usd, 7.00)

    def test_older_rows_without_recorded_gate_dollars_price_their_tokens(self) -> None:
        record_priced_tokens(self.run)
        EvalResult.objects.filter(eval_run=self.run).update(applicability_cached_tokens=ONE_MILLION)
        cost = run_grading_cost(self.run)
        # The cache reads are priced at Haiku's cached rate, not its full input rate.
        self.assertAlmostEqual(cost.gate_usd, 1.00 + 0.10)
        self.assertAlmostEqual(cost.judges_usd, 3.00)
        self.assertEqual((cost.gate_checks, cost.judge_calls), (1, 1))

    def test_a_batch_run_gets_the_batch_discount_on_both_stages(self) -> None:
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

    def test_an_eval_declared_as_steps_uses_its_stored_cost(self) -> None:
        # Its steps may have run on other models than judge_model, so the tokens aren't re-priced.
        EvalResult.objects.filter(eval_run=self.run).update(
            judge_provider="anthropic", judge_model="claude-sonnet-4-6", judge_prompt_tokens=ONE_MILLION, total_cost=0.42
        )
        EvalDefinition.objects.filter(results__eval_run=self.run).update(dag={"steps": {}, "verdict": {}})
        self.run.judge_mode = JudgeMode.BATCH
        self.run.save(update_fields=["judge_mode"])
        cost = run_grading_cost(self.run)
        self.assertAlmostEqual(cost.judges_usd, 0.42)
        self.assertEqual(cost.judge_prompt_tokens, ONE_MILLION)
        self.assertEqual(cost.unpriced_models, [])


@override_settings(APPLICABILITY_LLM="claude-haiku-4-5")
class JudgedPairCostTests(GateRunFixture, TestCase):
    """Pairs judged through EvalPairExecutor, so the rows are written the way a real run writes them."""

    def judge_one_pair(self, judge_usage: LLMUsage | None = None) -> EvalRun:
        if judge_usage is None:
            judge_usage = LLMUsage(input_tokens=ONE_MILLION)
        eval_definition = EvalDefinition.objects.create(
            content_id=uuid.uuid4(),
            slug="panel_judged",
            name="Panel judged",
            content_hash="h",
            judge_body="Judge {{transcript}}",
            applicability_body="Applies? {{transcript}}",
            applicability_judge_config=PANEL_GATE,
            judge_config=JUDGE_PANEL,
        )
        run = self.submit(eval_definition)
        EvalRunBuilder().create_stubs(run, [str(self.tx.uuid)], [str(eval_definition.content_id)])
        stub = EvalResult.objects.select_related("transcript", "eval_definition", "eval_run").get(eval_run=run)
        gate_call = AsyncMock(
            return_value=(ApplicabilityVerdict(applicable=True, reasoning="yes"), LLMUsage(input_tokens=ONE_MILLION))
        )
        judge_call = AsyncMock(return_value=(JudgeVerdict(passed=True, reasoning="ok"), judge_usage))
        with patch("careerbench_runner.evals.executor.run_applicability", gate_call), \
                patch("careerbench_runner.evals.services.run_judge", judge_call):
            EvalPairExecutor().execute(stub)
        return run

    def test_a_judge_panel_counts_its_gate_once_and_prices_every_call_on_its_own_model(self) -> None:
        run = self.judge_one_pair()
        cost = run_grading_cost(run)
        self.assertEqual((cost.gate_checks, cost.judge_calls), (1, 3))
        # The eval's own three-model gate: Opus 5.5 $4.00 + GPT-6.1 Sol $2.00 + GPT-6 Astra $10.00.
        # Not the run's applicability model (Haiku), and not all three votes at Opus's price.
        self.assertAlmostEqual(cost.gate_usd, 4.00 + 2.00 + 10.00)
        self.assertAlmostEqual(cost.judges_usd, 3.00 + 1.00 + 4.00)

    def test_derived_dollars_match_what_was_charged_when_the_rows_were_written(self) -> None:
        run = self.judge_one_pair()
        charged = run.results.aggregate(total=Sum("total_cost"))["total"]
        self.assertAlmostEqual(run_grading_cost(run).total_usd, charged)

    def test_judges_that_wrote_to_the_prompt_cache_are_priced_at_the_write_premium(self) -> None:
        writing_judge = LLMUsage(
            input_tokens=ONE_MILLION, cache_write_5m_tokens=ONE_MILLION, cache_write_1h_tokens=ONE_MILLION
        )
        run = self.judge_one_pair(judge_usage=writing_judge)
        judge_rows = run.results.exclude(judge_model="")
        for row in judge_rows:
            self.assertEqual(row.judge_prompt_tokens, 3 * ONE_MILLION)
            self.assertEqual(row.cache_write_tokens, {"judge": {"5m": ONE_MILLION, "1h": ONE_MILLION}})
        cost = run_grading_cost(run)
        # Each judge: plain input, plus 1.25x and 2x of it for the two writes (Sonnet + Haiku + Opus 5.5).
        self.assertAlmostEqual(cost.judges_usd, (3.00 + 1.00 + 4.00) * (1 + 1.25 + 2.0))
        charged = run.results.aggregate(total=Sum("total_cost"))["total"]
        self.assertAlmostEqual(cost.total_usd, charged)


class PassRateTests(ExplorerFixtureMixin, TestCase):
    def test_the_dataset_pass_rate_column_defaults_to_the_newest_completed_run(self) -> None:
        newest = add_graded_run(self.job, self.transcript, self.eval_def, name="newest", passed=False)
        add_graded_run(
            self.job, self.transcript, self.eval_def, name="judging", passed=True, status=JobStatus.IN_PROGRESS
        )
        detail = queries.build_job_detail(self.job)
        self.assertEqual(detail.pass_run.uuid, newest.uuid)
        self.assertEqual(detail.transcripts[0].pass_pct, 0)

    def test_a_chosen_run_sets_the_pass_rate_column(self) -> None:
        add_graded_run(self.job, self.transcript, self.eval_def, name="newest", passed=False)
        detail = queries.build_job_detail(self.job, pass_run_uuid=self.run.uuid)
        self.assertEqual(detail.pass_run.uuid, self.run.uuid)
        self.assertEqual(detail.transcripts[0].pass_pct, 100)

    def test_a_run_from_another_dataset_is_ignored(self) -> None:
        other_job = SyntheticJob.objects.create(name="other", status=JobStatus.COMPLETED, target=self.job.target)
        foreign = EvalRun.objects.create(name="foreign", status=JobStatus.COMPLETED, synthetic_job=other_job)
        detail = queries.build_job_detail(self.job, pass_run_uuid=foreign.uuid)
        self.assertEqual(detail.pass_run.uuid, self.run.uuid)

    def test_the_best_pass_rate_counts_only_completed_runs(self) -> None:
        EvalResult.objects.filter(eval_run=self.run).update(passed=False)
        add_graded_run(
            self.job, self.transcript, self.eval_def, name="judging", passed=True, status=JobStatus.IN_PROGRESS
        )
        self.assertEqual(queries.best_pass_pct_for_job(self.job), 0)
        add_graded_run(self.job, self.transcript, self.eval_def, name="better", passed=True)
        self.assertEqual(queries.best_pass_pct_for_job(self.job), 100)

    def test_a_dataset_never_evaluated_has_no_best_pass_rate(self) -> None:
        fresh = SyntheticJob.objects.create(name="fresh", status=JobStatus.COMPLETED, target=self.job.target)
        self.assertIsNone(queries.best_pass_pct_for_job(fresh))


class RunsListFilterTests(ExplorerFixtureMixin, TestCase):
    """run-1 (100%) and still-judging (ungraded) grade the default target; other-run (0%) grades other-coach."""

    def setUp(self) -> None:
        super().setUp()
        self.default_target = self.job.target
        self.other_target = Target.objects.create(
            name="other-coach", interface="echo", url="http://other.invalid", status=TargetStatus.READY
        )
        other_job = SyntheticJob.objects.create(name="other-data", status=JobStatus.COMPLETED, target=self.other_target)
        add_graded_run(other_job, self.transcript, self.eval_def, name="other-run", passed=False)
        EvalRun.objects.create(name="still-judging", status=JobStatus.IN_PROGRESS, synthetic_job=self.job)

    def shown_names(self, query_string: str) -> list[str]:
        page = build_runs_page(QueryDict(query_string))
        return [run.name for run in page.runs if run.uuid not in page.hidden_uuids]

    def test_picks_in_one_dropdown_widen_and_other_filters_narrow(self) -> None:
        both_targets = f"target={self.default_target.uuid}&target={self.other_target.uuid}"
        self.assertCountEqual(self.shown_names(both_targets), ["run-1", "other-run", "still-judging"])

        running_on_default = f"target={self.default_target.uuid}&status=running"
        self.assertEqual(self.shown_names(running_on_default), ["still-judging"])

        self.assertEqual(self.shown_names("q=OTHER-COACH"), ["other-run"])
        self.assertEqual(self.shown_names("q=other-data&status=running"), [])

    def test_option_counts_are_totals_and_unused_targets_go_last(self) -> None:
        Target.objects.create(name="aaa-unused", interface="echo", url="http://unused.invalid", status=TargetStatus.READY)

        page = build_runs_page(QueryDict("status=failed"))

        echo_options = [option for group in page.target_groups for option in group.options]
        counts = {option.label: option.count for option in echo_options}
        self.assertEqual(counts, {self.default_target.name: 2, "other-coach": 1, "aaa-unused": 0})
        self.assertEqual(echo_options[-1].label, "aaa-unused")
        status_counts = {option.value: option.count for option in page.status_options}
        self.assertEqual(status_counts, {"completed": 2, "running": 1, "failed": 0})

    def test_pass_rate_sorts_put_ungraded_runs_last(self) -> None:
        self.assertEqual(self.shown_names("sort=pass_desc"), ["run-1", "other-run", "still-judging"])
        self.assertEqual(self.shown_names("sort=pass_asc"), ["other-run", "run-1", "still-judging"])

    def test_a_target_that_no_longer_exists_does_not_filter(self) -> None:
        page = build_runs_page(QueryDict(f"target={uuid.uuid4()}"))

        self.assertEqual(page.shown_count, 3)
        self.assertEqual(page.chips, [])


class DatasetsListFilterTests(ExplorerFixtureMixin, TestCase):
    """synth-job runs on the default target; other-data on other-coach with a different persona model."""

    def setUp(self) -> None:
        super().setUp()
        other_target = Target.objects.create(
            name="other-coach", interface="echo", url="http://other.invalid", status=TargetStatus.READY
        )
        SyntheticJob.objects.create(
            name="other-data",
            status=JobStatus.IN_PROGRESS,
            target=other_target,
            persona_llm={"provider": "anthropic", "model_identifier": "claude-haiku-4-5"},
        )

    def shown_names(self, query_string: str, status: str = "") -> list[str]:
        datasets = queries.list_job_summaries(status=status)
        page = build_datasets_page(QueryDict(query_string), datasets)
        return [dataset.name for dataset in datasets if dataset.uuid not in page.hidden_uuids]

    def test_persona_model_and_search_narrow_the_list(self) -> None:
        self.assertEqual(self.shown_names("persona_model=claude-haiku-4-5"), ["other-data"])
        self.assertEqual(self.shown_names("q=other-coach&interface=echo"), ["other-data"])
        self.assertEqual(self.shown_names("q=other-coach&persona_model=claude-haiku-4-5", status="completed"), [])

    def test_option_counts_include_datasets_outside_the_status_tab(self) -> None:
        completed = queries.list_job_summaries(status="completed")

        page = build_datasets_page(QueryDict(""), completed)

        persona_counts = {option.value: option.count for option in page.persona_model_options}
        self.assertEqual(persona_counts["claude-haiku-4-5"], 1)
        self.assertEqual(page.dataset_total, 2)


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
        response = creator.get("/jobs/new/")
        explore_results = response.content.decode().split('id="nav-results"', 1)[1].split("</div>", 1)[0]
        self.assertIn('href="/jobs/"', explore_results)
        self.assertIn('href="/runs/"', explore_results)
        self.assertEqual(response.context["nav_section"], "synthetic")
        self.assertEqual(creator.get("/jobs/").context["nav_section"], "datasets")

    def test_the_datasets_list_filters_by_status(self) -> None:
        generating = SyntheticJob.objects.create(name="still-going", status=JobStatus.IN_PROGRESS, target=self.job.target)
        response = self.client.get("/jobs/?status=generating")
        self.assertContains(response, f"/jobs/{generating.uuid}/")
        self.assertNotContains(response, f"/jobs/{self.job.uuid}/")
        completed = self.client.get("/jobs/?status=completed")
        self.assertContains(completed, f"/jobs/{self.job.uuid}/")
        self.assertNotContains(completed, f"/jobs/{generating.uuid}/")

    def test_a_dataset_conversation_links_to_each_run_that_graded_it(self) -> None:
        response = self.client.get(f"/jobs/{self.job.uuid}/conversation/{self.transcript.uuid}/")
        self.assertContains(response, f"/runs/{self.run.uuid}/conversation/{self.transcript.uuid}/")

    def test_a_long_transcript_folds_its_later_messages_without_dropping_them(self) -> None:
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
        self.assertContains(response, "Message 12")

    def test_the_runs_list_opens_filtered_from_the_url(self) -> None:
        EvalRun.objects.create(name="still-judging", status=JobStatus.IN_PROGRESS, synthetic_job=self.job)

        response = self.client.get("/runs/?status=running")

        page = response.context["page"]
        self.assertEqual(page.shown_count, 1)
        self.assertEqual(page.total_count, 2)

    def test_the_run_overview_shows_each_evals_reach_and_cost(self) -> None:
        record_priced_tokens(self.run)
        response = self.client.get(f"/runs/{self.run.uuid}/overview/")
        self.assertContains(response, "$4.00")
        self.assertContains(response, "1 of 1 conversation")
        self.assertContains(response, "No gate &middot; always applies")

    def test_going_back_to_an_uncached_tab_gets_the_whole_page(self) -> None:
        response = self.client.get(
            f"/runs/{self.run.uuid}/grid/", HTTP_HX_REQUEST="true", HTTP_HX_HISTORY_RESTORE_REQUEST="true"
        )
        self.assertContains(response, "What was run")

    def test_the_run_overview_conversations_tab_links_each_conversation(self) -> None:
        response = self.client.get(f"/runs/{self.run.uuid}/overview/?tab=conversations")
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

    def test_the_csv_applied_count_leaves_out_not_applicable_and_pending_pairs(self) -> None:
        for slug, applicable, status in (
            ("ruled_out", False, EvalResultStatus.COMPLETED),
            ("still_waiting", True, EvalResultStatus.PENDING),
        ):
            eval_definition = EvalDefinition.objects.create(
                content_id=uuid.uuid4(), slug=slug, name=slug, judge_body="?", content_hash=slug
            )
            EvalResult.objects.create(
                eval_run=self.run,
                transcript=self.transcript,
                eval_definition=eval_definition,
                eval_tree="tree",
                applicable=applicable,
                status=status,
            )
        response = self.client.get(f"/runs/{self.run.uuid}/export.csv?by=conversation")
        (row,) = csv.DictReader(io.StringIO(response.content.decode()))
        self.assertEqual(row["transcript_uuid"], str(self.transcript.uuid))
        self.assertEqual((row["pairs"], row["applied"], row["passed"], row["not_applicable"]), ("3", "1", "1", "1"))
        self.assertEqual(float(row["pass_rate"]), 1.0)

    def test_a_graded_conversation_shows_generation_and_grading_costs(self) -> None:
        record_priced_tokens(self.run)
        Transcript.objects.filter(pk=self.transcript.pk).update(persona_total_cost=0.05, total_cost=0.07)
        response = self.client.get(f"/runs/{self.run.uuid}/conversation/{self.transcript.uuid}/")
        for amount in ("$0.05", "$0.07", "$1.00", "$3.00"):
            self.assertContains(response, amount)

    def test_the_csv_exports_say_whether_the_runs_cost_is_incomplete(self) -> None:
        for by in ("eval", "conversation"):
            response = self.client.get(f"/runs/{self.run.uuid}/export.csv?by={by}")
            (row,) = csv.DictReader(io.StringIO(response.content.decode()))
            self.assertEqual(row["costs_incomplete"], "no")

        EvalRun.objects.filter(pk=self.run.pk).update(costs_incomplete=True)

        for by in ("eval", "conversation"):
            response = self.client.get(f"/runs/{self.run.uuid}/export.csv?by={by}")
            (row,) = csv.DictReader(io.StringIO(response.content.decode()))
            self.assertEqual(row["costs_incomplete"], "yes")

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
        self.assertContains(response, "claude-haiku-4-5")
