"""The coverage matrix, and the goals listed on an eval page. Both use eval_applies_to_goal."""
from __future__ import annotations

from django.http import QueryDict
from django.test import Client, TestCase, override_settings

from careerbench_runner.content.models import ContentSnapshot
from careerbench_runner.explorer import bench_queries, coverage_queries
from careerbench_runner.explorer.tests.test_bench import make_eval, make_goal
from careerbench_runner.explorer.tests.test_explorer import _TEST_STORAGES
from careerbench_runner.explorer.tests.test_explorer_actions import StaffClientMixin

GOAL_VOCABULARY = {
    "content_category": {"position": 0, "order": ["resume", "interview"], "values": {}},
}
EVAL_VOCABULARY = {
    "content_category": {"position": 0, "order": ["interview", "resume", "general"], "values": {}},
}


def propose(goal):
    goal.status = "proposed"
    goal.save()
    return goal


@override_settings(STORAGES=_TEST_STORAGES)
class AppliesRuleTests(TestCase):
    def test_shared_topic_or_general(self) -> None:
        applies = bench_queries.eval_applies_to_goal
        self.assertTrue(applies({"resume"}, {"resume", "interview"}))
        self.assertFalse(applies({"resume"}, {"interview"}))
        self.assertTrue(applies({"general"}, set()))
        self.assertTrue(applies({"general", "resume"}, {"interview"}))

    def test_goal_page_still_lists_topic_evals_before_general_ones(self) -> None:
        make_goal("address_gaps", labels={"content_category": ["resume"]})
        make_eval("general_one")
        make_eval("resume_one", labels={"content_category": ["resume"]})
        make_eval("interview_one", labels={"content_category": ["interview"]})
        make_eval("proposed_resume", labels={"content_category": ["resume"]}, status="proposed")

        page = bench_queries.goal_page("address_gaps")
        self.assertEqual([card.slug for card in page.evals], ["resume_one", "general_one"])

    def test_goals_for_eval_skips_other_topics_and_proposed(self) -> None:
        resume = make_eval("resume_check", labels={"content_category": ["resume"]})
        make_goal("build_resume", labels={"content_category": ["resume"]})
        make_goal("prep_interview", labels={"content_category": ["interview"]})
        propose(make_goal("draft_resume", labels={"content_category": ["resume"]}))

        slugs = [card.slug for card in bench_queries.goals_for_eval(bench_queries.eval_card(resume))]
        self.assertEqual(slugs, ["build_resume"])


@override_settings(STORAGES=_TEST_STORAGES)
class CoveragePageTests(StaffClientMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        ContentSnapshot.objects.create(
            commit="abc12345",
            branch="main",
            vocabularies={"goals": GOAL_VOCABULARY, "evals": EVAL_VOCABULARY},
        )
        make_goal("build_resume", labels={"content_category": ["resume"]})
        make_goal("fix_resume", labels={"content_category": ["resume", "interview"]})
        make_goal("prep_interview", labels={"content_category": ["interview"]})
        propose(make_goal("draft_goal", labels={"content_category": ["resume"]}))
        make_eval("resume_check", labels={"content_category": ["resume"]})
        make_eval("always")
        make_goal("demo_resume", labels={"content_category": ["resume"]})

    def cell(self, page, goal: str, eval_slug: str) -> bool:
        columns = [column.card.slug for column in page.columns]
        row = next(row for row in page.rows if row.card.slug == goal)
        return row.marks[columns.index(eval_slug)]

    def test_matrix_marks_shared_topics_and_general_evals(self) -> None:
        page = coverage_queries.coverage_page(QueryDict(""))
        self.assertEqual([column.card.slug for column in page.columns], ["resume_check", "always"])
        self.assertEqual([row.card.slug for row in page.rows], ["build_resume", "fix_resume", "prep_interview"])
        self.assertEqual(self.cell(page, "build_resume", "resume_check"), "topic")
        self.assertEqual(self.cell(page, "prep_interview", "resume_check"), "")
        self.assertEqual(self.cell(page, "prep_interview", "always"), "general")
        self.assertEqual(page.related_pairs, 5)
        self.assertNotIn("demo_resume", [row.card.slug for row in page.rows])
        self.assertNotIn("draft_goal", [row.card.slug for row in page.rows])
        self.assertEqual([filt.title for filt in page.filters], ["Goals", "Criteria"])
        self.assertEqual(
            [option.value for option in page.filters[0].options],
            ["build_resume", "fix_resume", "prep_interview"],
        )

    def test_category_summary_counts_each_topic_a_side_carries(self) -> None:
        page = coverage_queries.coverage_page(QueryDict(""))
        self.assertEqual([column.label for column in page.summary_columns], ["Resume", "General"])
        counts = {row.label: [cell.count for cell in row.cells] for row in page.summary_rows}
        # fix_resume carries both topics, so it counts in each goal row.
        self.assertEqual(counts["Resume"], [2, 2])
        self.assertEqual(counts["Interview"], [1, 2])
        resume = next(row for row in page.summary_rows if row.value == "resume")
        self.assertIn("goal_category=resume", resume.cells[0].url)
        self.assertIn("eval_category=resume", resume.cells[0].url)
        self.assertNotIn("goal=", resume.cells[0].url)

    def test_filters_narrow_rows_columns_and_the_summary(self) -> None:
        by_topic = coverage_queries.coverage_page(QueryDict("goal_category=interview"))
        self.assertEqual([row.card.slug for row in by_topic.rows], ["fix_resume", "prep_interview"])
        interview = next(row for row in by_topic.summary_rows if row.value == "interview")
        self.assertTrue(interview.active)
        self.assertFalse(any(option.checked for option in by_topic.filters[0].options))
        # The table stays the whole bench, so the other row is still there to click.
        self.assertIn("resume", [row.value for row in by_topic.summary_rows])

        by_cell = coverage_queries.coverage_page(QueryDict("goal_category=resume&eval_category=resume"))
        self.assertEqual([row.card.slug for row in by_cell.rows], ["build_resume", "fix_resume"])
        self.assertEqual([column.card.slug for column in by_cell.columns], ["resume_check"])
        cell = next(row for row in by_cell.summary_rows if row.value == "resume").cells[0]
        self.assertTrue(cell.active)
        self.assertNotIn("goal_category", cell.url)

        by_goal = coverage_queries.coverage_page(QueryDict("goal=build_resume&eval=resume_check"))
        self.assertEqual([row.card.slug for row in by_goal.rows], ["build_resume"])
        self.assertEqual([column.card.slug for column in by_goal.columns], ["resume_check"])

    def test_page_renders_for_staff_and_csv_matches_the_matrix(self) -> None:
        response = self.client.get("/bench/coverage/?goal_category=resume")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["nav_section"], "coverage")
        html = response.content.decode()
        self.assertIn("2 of 3 goals", html)
        self.assertIn("Build Resume", html)
        self.assertIn("Click a number to show those goals and those criteria", html)
        self.assertIn("Shares a topic", html)
        self.assertIn("cell general", html)
        self.assertIn("✓", html)
        self.assertIn("goal_category=resume", html)
        self.assertIn("eval_category=resume", html)
        self.assertNotIn("/bench/goals/prep_interview/", html)
        self.assertNotIn("data-coverage-parent", html)
        self.assertNotIn("Include general evals", html)
        self.assertNotIn("Show proposed", html)

        csv_response = self.client.get("/bench/coverage/?goal=build_resume&format=csv")
        self.assertIn("text/csv", csv_response["Content-Type"])
        self.assertIn("coverage.csv", csv_response["Content-Disposition"])
        self.assertEqual(
            csv_response.content.decode().splitlines(),
            ["goal \\ criterion,resume_check,always", "build_resume,x,x"],
        )

    def test_anonymous_visitors_are_sent_to_sign_in(self) -> None:
        response = Client().get("/bench/coverage/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/", response["Location"])

    def test_eval_page_lists_the_goals_it_applies_to(self) -> None:
        html = self.client.get("/bench/evals/resume_check/").content.decode()
        self.assertIn("Goals this criterion applies to", html)
        self.assertIn("Build Resume", html)
        self.assertIn("Fix Resume", html)
        self.assertNotIn("Prep Interview", html)
        self.assertNotIn("Draft Goal", html)
        self.assertNotIn("See all", html)
        self.assertIn("See coverage", html)
        self.assertIn("/bench/coverage/?eval=resume_check", html)

        for index in range(7):
            make_goal(f"extra_resume_{index}", labels={"content_category": ["resume"]})
        html = self.client.get("/bench/evals/resume_check/").content.decode()
        self.assertIn("See all 9", html)
        self.assertIn("/bench/goals/?content_category=resume", html)
        self.assertIn("See coverage", html)
        self.assertIn("/bench/coverage/?eval=resume_check", html)
        self.assertEqual(bench_queries.eval_page("always").goals_url, "/bench/goals/")

    def test_goal_page_links_to_its_coverage(self) -> None:
        html = self.client.get("/bench/goals/build_resume/").content.decode()
        self.assertIn("See coverage", html)
        self.assertIn("/bench/coverage/?goal=build_resume", html)
        self.assertNotIn("See all", html)

    def test_removing_a_filter_chip_drops_only_that_value(self) -> None:
        page = coverage_queries.coverage_page(QueryDict("goal_category=resume&goal_category=interview"))
        resume = next(chip for chip in page.chips if chip.label == "Resume")
        self.assertIn("goal_category=interview", resume.url)
        self.assertNotIn("goal_category=resume", resume.url)
