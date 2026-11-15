"""The Candidates tabs on the bench browse pages, the candidate detail pages, and their isolation from runs."""
from __future__ import annotations

import uuid

from django.test import TestCase, override_settings
from django.urls import reverse

from careerbench_runner.content.models import Candidate, ContentSnapshot
from careerbench_runner.explorer.forms import EvaluateForm, JobForm
from careerbench_runner.explorer.tests.test_bench import make_eval, make_goal, make_persona, shown_heading
from careerbench_runner.explorer.tests.test_explorer import _TEST_STORAGES
from careerbench_runner.explorer.tests.test_explorer_actions import StaffClientMixin

THEME_VOCABULARY = {
    "theme": {
        "position": 0,
        "order": ["clarify", "tone"],
        "multiple": True,
        "values": {
            "clarify": {"label": "Asks clarifying questions / gathers context", "description": "Asks for missing context."},
            "tone": {"label": "Empathy, encouragement and non-judgement", "description": "Acknowledges feelings."},
        },
    }
}

PERSONA_VOCABULARY = {
    "career_stage": {"position": 0, "order": ["high_school", "college", "early_career"], "values": {}},
    "realism": {"position": 1, "order": ["pending_validation"], "values": {}},
}

GOAL_VOCABULARY = {
    "content_category": {"position": 0, "order": ["career_exploration", "education"], "values": {}},
    "goal_type": {"position": 1, "order": ["decide"], "values": {}},
    "journey_stage": {"position": 2, "order": ["explore"], "values": {}},
}


def make_candidate(kind: str, slug: str, name: str, labels: dict, description: str = "", body: str = "") -> Candidate:
    return Candidate.objects.create(
        kind=kind,
        content_id=uuid.uuid4(),
        slug=slug,
        name=name,
        description=description or f"About {name}.",
        body=body or f"**Summary**: About {name}.\n\n**Personal context**: Busy.",
        labels=labels,
        content_hash="h",
    )


@override_settings(STORAGES=_TEST_STORAGES)
class CandidateBrowseTests(StaffClientMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        vocabularies = {"candidate_evals": THEME_VOCABULARY, "personas": PERSONA_VOCABULARY, "goals": GOAL_VOCABULARY}
        ContentSnapshot.objects.create(commit="3f2a91c0", branch="main", vocabularies=vocabularies)
        make_eval("facts")
        make_eval("proposed_eval", status="proposed")
        make_persona("bench_learner")
        make_candidate(
            "evals",
            "asks_field_first",
            "Asks field first",
            {"theme": ["clarify"]},
            description="A good response should ask about the user's field of study first.",
        )
        make_candidate(
            "evals",
            "acknowledges_feelings",
            "Acknowledges feelings",
            {"theme": ["tone"]},
            description="A good response should acknowledge how the user feels.",
        )
        make_candidate("personas", "appalachian_aspiring_welder", "Cody", {"career_stage": "early_career"})
        make_candidate("personas", "vocational_logistics_student", "Daniela", {"career_stage": "high_school"})
        make_candidate(
            "goals",
            "start_a_welding_career",
            "Start a welding career",
            {"content_category": ["career_exploration", "education"], "goal_type": "decide", "journey_stage": "explore"},
            body="**Scenario**: The learner wants to weld.\n\n**Opening message**: How do I start?",
        )

    def test_eval_candidates_are_criteria_rows_with_theme_names(self) -> None:
        response = self.client.get(reverse("explorer:bench_candidates", args=["evals"]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertEqual(shown_heading(html), (2, 2))
        self.assertIn("2</span> candidates</h2>", html)
        self.assertContains(response, "Candidates for future inclusion in the bench")
        self.assertContains(response, "These criteria are candidates. They come from a community elicitation")
        self.assertContains(response, "A good response should ask about the user&#x27;s field of study first.")
        self.assertContains(response, "Asks clarifying questions / gathers context")
        self.assertContains(response, "Only themes used by a candidate are shown.")
        self.assertNotContains(response, 'href="/bench/candidates/evals/asks_field_first/"')
        self.assertNotContains(response, "Show proposed")

    def test_the_tabs_count_published_bench_items_and_mark_the_current_one(self) -> None:
        response = self.client.get(reverse("explorer:bench_candidates", args=["evals"]))
        html = response.content.decode()
        self.assertIn('Benchmark criteria <span class="cb-tab-count">1</span>', html)
        self.assertIn('aria-current="page">Candidates <span class="cb-tab-count">2</span>', html)

        bench = self.client.get(reverse("explorer:bench_evals")).content.decode()
        self.assertIn('aria-current="page">Benchmark criteria <span class="cb-tab-count">1</span>', bench)
        self.assertIn(f'href="{reverse("explorer:bench_candidates", args=["evals"])}"', bench)

    def test_a_bench_page_without_candidates_has_no_tabs(self) -> None:
        Candidate.objects.filter(kind="goals").delete()
        make_goal("bench_goal")
        response = self.client.get(reverse("explorer:bench_goals"))
        self.assertNotContains(response, "cb-tabs")

    def test_theme_filter_applies_on_the_first_render(self) -> None:
        response = self.client.get(reverse("explorer:bench_candidates", args=["evals"]), {"theme": "tone"})
        html = response.content.decode()
        self.assertEqual(shown_heading(html), (1, 2))
        self.assertIn("Empathy, encouragement and non-judgement", html)

    def test_persona_candidates_filter_by_career_stage_only(self) -> None:
        response = self.client.get(reverse("explorer:bench_candidates", args=["personas"]))
        self.assertContains(response, "These personas are candidates. They come from a community elicitation")
        self.assertContains(response, "Career stage")
        self.assertNotContains(response, "Realism</legend>")
        self.assertContains(response, "Awaiting validation · not used in benchmark runs")
        self.assertContains(response, "Personas have no topic")
        self.assertContains(response, reverse("explorer:bench_candidate", args=["personas", "appalachian_aspiring_welder"]))

    def test_goal_cards_show_topic_type_and_stage_pills(self) -> None:
        response = self.client.get(reverse("explorer:bench_candidates", args=["goals"]))
        self.assertContains(response, "These goals are candidates. They come from a community elicitation")
        self.assertContains(response, "Career topic</legend>")
        pill_titles = (
            "Career topic: Career exploration",
            "Career topic: Education",
            "Goal type: Decide",
            "Journey stage: Explore",
        )
        for pill_title in pill_titles:
            self.assertContains(response, f'title="{pill_title}"')
        self.assertContains(response, "Awaiting validation · not used in benchmark runs")

    def test_the_sidebar_highlights_the_kinds_section(self) -> None:
        response = self.client.get(reverse("explorer:bench_candidates", args=["goals"]))
        self.assertEqual(response.context["nav_section"], "goals")

    def test_an_unknown_kind_is_404(self) -> None:
        response = self.client.get(reverse("explorer:bench_candidates", args=["judges"]))
        self.assertEqual(response.status_code, 404)


@override_settings(STORAGES=_TEST_STORAGES)
class CandidateDetailTests(StaffClientMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        ContentSnapshot.objects.create(commit="3f2a91c0", vocabularies={"personas": PERSONA_VOCABULARY})
        make_candidate("personas", "appalachian_aspiring_welder", "Cody", {"career_stage": "early_career"})
        make_candidate("evals", "asks_field_first", "Asks field first", {"theme": ["clarify"]})

    def test_persona_page_renders_its_sections_and_label_links(self) -> None:
        response = self.client.get(reverse("explorer:bench_candidate", args=["personas", "appalachian_aspiring_welder"]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<h1")
        self.assertContains(response, "Cody")
        self.assertContains(response, "Personal context</h3>")
        self.assertContains(response, "These personas are candidates. They come from a community elicitation")
        self.assertContains(response, "Candidate persona</span>")
        self.assertContains(response, "/bench/candidates/personas/?career_stage=early_career")

    def test_evals_have_no_detail_page_and_unknown_slugs_are_404(self) -> None:
        for kind, slug in (("evals", "asks_field_first"), ("personas", "nobody"), ("judges", "x")):
            with self.subTest(kind=kind, slug=slug):
                response = self.client.get(reverse("explorer:bench_candidate", args=[kind, slug]))
                self.assertEqual(response.status_code, 404)


class CandidateIsolationTests(TestCase):
    def test_candidates_never_reach_the_job_or_evaluation_forms(self) -> None:
        bench_persona = make_persona("bench_learner")
        bench_goal = make_goal("bench_goal")
        bench_eval = make_eval("facts")
        make_candidate("personas", "candidate_learner", "Cody", {})
        make_candidate("goals", "candidate_goal", "Weld", {})
        make_candidate("evals", "candidate_eval", "Asks first", {"theme": ["clarify"]})

        job_form = JobForm()
        self.assertEqual(list(job_form.fields["personas"].queryset), [bench_persona])
        self.assertEqual(list(job_form.fields["goals"].queryset), [bench_goal])
        evaluate_form = EvaluateForm()
        self.assertEqual(list(evaluate_form.fields["evals"].queryset), [bench_eval])
