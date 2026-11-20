"""Cost and prompt-cache fields on the jobs admin pages."""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from careerbench_runner.core.admin import short_uuid
from careerbench_runner.explorer.tests.test_explorer import _TEST_STORAGES, ExplorerFixtureMixin
from careerbench_runner.jobs.admin import cache_read_summary, total_cache_writes
from careerbench_runner.jobs.models import EvalResult, Transcript

User = get_user_model()


class CacheReadSummaryTests(SimpleTestCase):
    def test_share_counts_reads_against_the_whole_prompt(self) -> None:
        summary = cache_read_summary(prompt_tokens=8000, cached_tokens=12000, written_tokens=3000)
        self.assertEqual(summary, "60% read from cache (12,000 read · 3,000 written · 5,000 uncached)")

    def test_no_prompt_tokens_shows_a_dash(self) -> None:
        self.assertEqual(cache_read_summary(prompt_tokens=0, cached_tokens=0, written_tokens=0), "—")

    def test_writes_add_up_across_ttls(self) -> None:
        store = {"persona": {"5m": 300, "1h": 200}, "advisor": {"5m": 50}}
        self.assertEqual(total_cache_writes(store, "persona"), 500)

    def test_a_missing_side_has_no_writes(self) -> None:
        self.assertEqual(total_cache_writes({}, "judge"), 0)
        self.assertEqual(total_cache_writes(None, "judge"), 0)


@override_settings(STORAGES=_TEST_STORAGES)
class AdminCostPageTests(ExplorerFixtureMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        user = User.objects.create_superuser("admin@example.com", password="pw")
        self.client = Client()
        self.client.force_login(user)

    def get(self, url: str) -> str:
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_job_page_splits_generation_cost_and_flags_unknown_learner_cost(self) -> None:
        Transcript.objects.filter(pk=self.transcript.pk).update(total_cost=0.5, persona_total_cost=None)
        page = self.get(reverse("admin:jobs_syntheticjob_change", args=[self.job.pk]))
        self.assertIn("$0.50 + unknown (learner unknown · AI coach $0.50)", page)
        self.assertIn("conversations with an unknown cost: 1", page)

    def test_job_page_shows_the_learner_cache_read_share(self) -> None:
        Transcript.objects.filter(pk=self.transcript.pk).update(
            persona_prompt_tokens=8000,
            persona_cached_tokens=12000,
            cache_write_tokens={"persona": {"5m": 3000}},
        )
        page = self.get(reverse("admin:jobs_syntheticjob_change", args=[self.job.pk]))
        self.assertIn("60% read from cache", page)

    def test_transcript_page_shows_learner_and_coach_cache_usage(self) -> None:
        Transcript.objects.filter(pk=self.transcript.pk).update(
            persona_prompt_tokens=8000,
            persona_cached_tokens=12000,
            cached_tokens=4000,
            cache_write_tokens={"persona": {"5m": 3000}, "advisor": {"5m": 1000}},
        )
        page = self.get(reverse("admin:jobs_transcript_change", args=[self.transcript.pk]))
        self.assertIn("60% read from cache", page)
        self.assertIn("4,000 read · 1,000 written", page)

    def test_unknown_cost_filter_keeps_only_unrecorded_learners(self) -> None:
        Transcript.objects.filter(pk=self.transcript.pk).update(persona_total_cost=None)
        changelist = reverse("admin:jobs_transcript_changelist")
        transcript_id = short_uuid(self.transcript.uuid)
        unknown_page = self.get(f"{changelist}?unknown_cost=learner")
        coach_page = self.get(f"{changelist}?unknown_cost=coach")
        self.assertIn(transcript_id, unknown_page)
        self.assertNotIn(transcript_id, coach_page)

    def test_run_page_shows_grading_cost_and_the_incomplete_flag(self) -> None:
        self.run.costs_incomplete = True
        self.run.save(update_fields=["costs_incomplete"])
        page = self.get(reverse("admin:jobs_evalrun_change", args=[self.run.pk]))
        self.assertIn("Grading cost", page)
        self.assertIn("incomplete: recorded before gate and judge costs were tracked separately", page)

    def test_run_list_can_filter_on_incomplete_costs(self) -> None:
        changelist = reverse("admin:jobs_evalrun_changelist")
        page = self.get(f"{changelist}?costs_incomplete__exact=0")
        self.assertIn("run-1", page)

    def test_result_page_shows_the_judge_cache_read_share(self) -> None:
        result = EvalResult.objects.get(eval_run=self.run)
        result.judge_prompt_tokens = 1000
        result.judge_cached_tokens = 3000
        result.cache_write_tokens = {"judge": {"1h": 1000}}
        result.save()
        page = self.get(reverse("admin:jobs_evalresult_change", args=[result.pk]))
        self.assertIn("75% read from cache (3,000 read · 1,000 written · 0 uncached)", page)
