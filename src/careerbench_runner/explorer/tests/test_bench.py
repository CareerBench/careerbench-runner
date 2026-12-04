"""The bench explorer: browse and detail pages for evals, personas and goals."""
from __future__ import annotations

import re
import uuid

from django.http import QueryDict
from django.test import SimpleTestCase, TestCase, override_settings

from careerbench_runner.content.models import ContentSnapshot, EvalDefinition, GoalDefinition, Persona
from careerbench_runner.explorer import bench_queries
from careerbench_runner.explorer.tests.test_explorer import _TEST_STORAGES
from careerbench_runner.explorer.tests.test_explorer_actions import StaffClientMixin

EVAL_VOCABULARY = {
    "content_category": {"position": 0, "order": ["resume", "general"], "values": {"resume": "", "general": ""}},
    "skill_area": {"position": 1, "order": ["domain_guidance"], "values": {"domain_guidance": ""}},
    "confidence": {"position": 2, "order": ["strong", "moderate", "directional", "pending_validation"], "values": {}},
}


def make_eval(slug: str, status: str = "published", **fields) -> EvalDefinition:
    labels = {"content_category": ["general"], "skill_area": "domain_guidance", "confidence": "pending_validation"}
    labels.update(fields.pop("labels", {}))
    return EvalDefinition.objects.create(
        content_id=uuid.uuid4(),
        slug=slug,
        name=slug.replace("_", " ").title(),
        description=f"Does the advisor {slug}?",
        status=status,
        labels=labels,
        judge_body=fields.pop("judge_body", "# Title\n\n## Criteria\n\nPass when it helps.\n\n{{transcript}}\n"),
        content_hash="h",
        **fields,
    )


def make_persona(slug: str, labels: dict | None = None, status: str = "published") -> Persona:
    return Persona.objects.create(
        slug=slug,
        name=slug.replace("_", " ").title(),
        description="A learner.",
        status=status,
        labels=labels or {},
        user_persona="**Summary**: A learner.\n\n**Personal context**: Busy.",
        content_id=uuid.uuid4(),
    )


def make_goal(slug: str, labels: dict | None = None) -> GoalDefinition:
    return GoalDefinition.objects.create(
        content_id=uuid.uuid4(),
        slug=slug,
        name=slug.replace("_", " ").title(),
        description="Learn something.",
        labels=labels or {},
        body="Who This Is For\n\nPeople with gaps.\n\nHow to keep it brief\n",
        content_hash="h",
    )


def shown_heading(html: str) -> tuple[int, int]:
    match = re.search(r"<span data-shown-count>(\d+)</span> of <span data-total-count>(\d+)</span>", html)
    return int(match.group(1)), int(match.group(2))


@override_settings(STORAGES=_TEST_STORAGES)
class BenchBrowseTests(StaffClientMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        ContentSnapshot.objects.create(commit="3f2a91c0", branch="main", vocabularies={"evals": EVAL_VOCABULARY})
        make_eval("facts")
        make_eval("tailor_to_jd", labels={"content_category": ["resume"]})
        make_eval("resume_format", labels={"content_category": ["resume"]})
        make_eval("draft_eval", status="proposed")

    def test_lists_published_evals_and_hides_drafts(self) -> None:
        response = self.client.get("/bench/evals/")
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(shown_heading(html), (3, 3))
        self.assertIn("main @ 3f2a91c", html)
        self.assertIn("Show proposed (1)", html)

    def test_drafts_toggle_includes_drafts(self) -> None:
        html = self.client.get("/bench/evals/?drafts=1").content.decode()
        self.assertEqual(shown_heading(html), (4, 4))
        self.assertIn("cb-badge-draft", html)

    def test_items_removed_from_the_content_repo_are_not_listed(self) -> None:
        make_eval("removed_eval", status="removed")
        make_persona("removed_persona", status="removed")
        for url in ("/bench/evals/", "/bench/evals/?drafts=1", "/bench/personas/?drafts=1"):
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                self.assertNotIn("Removed Eval", html)
                self.assertNotIn("Removed Persona", html)
        self.assertEqual(shown_heading(self.client.get("/bench/evals/?drafts=1").content.decode()), (4, 4))

    def test_query_string_filters_the_first_render(self) -> None:
        html = self.client.get("/bench/evals/?content_category=resume").content.decode()
        self.assertEqual(shown_heading(html), (2, 3))
        self.assertIn('aria-label="Remove filter Resume"', html)

    def test_search_and_filter_combine(self) -> None:
        html = self.client.get("/bench/evals/?content_category=general&q=tailor").content.decode()
        self.assertEqual(shown_heading(html), (0, 3))

    def test_sort_by_name(self) -> None:
        cards = bench_queries.browse_page("evals", QueryDict("sort=name")).cards
        self.assertEqual(cards[0].slug, "draft_eval")

    def test_research_grounded_eval_reads_na_and_sorts_after_strong(self) -> None:
        make_eval("strong_eval", labels={"confidence": "strong"})
        make_eval("moderate_eval", labels={"confidence": "moderate"})
        make_eval(
            "grounded_next_step_recommendations",
            labels={"confidence": "not_applicable"},
            research_grounding="oaw_stars",
        )
        cards = bench_queries.browse_page("evals", QueryDict("")).cards
        slugs = [card.slug for card in cards]
        self.assertEqual(slugs[:3], ["strong_eval", "grounded_next_step_recommendations", "moderate_eval"])
        grounded = cards[1]
        self.assertEqual(grounded.confidence_label, "N/A")
        self.assertEqual(grounded.meter, [])

    def test_facet_counts_ignore_their_own_group(self) -> None:
        page = bench_queries.browse_page("evals", QueryDict("content_category=general"))
        topics = next(group for group in page.groups if group.dimension == "content_category")
        counts = {option.value: option.count for option in topics.options}
        self.assertEqual(counts, {"resume": 2, "general": 1})
        self.assertEqual([group.dimension for group in page.groups][:2], ["content_category", "skill_area"])

    def test_dynamic_evals_have_their_own_catalogue(self) -> None:
        steps = {"gate": {"type": "llm"}, "match": {"type": "decision"}, "score": {"type": "python"}, "share": {"type": "python"}}
        make_eval("grounded", labels={"content_category": ["resume"]}, judge_body="", dag={"steps": steps, "verdict": {}})
        evals = self.client.get("/bench/evals/").content.decode()
        self.assertEqual(shown_heading(evals), (3, 3))
        self.assertNotIn("Grounded", evals)
        dynamic = self.client.get("/bench/dynamic-evals/?content_category=resume").content.decode()
        self.assertEqual(shown_heading(dynamic), (1, 1))
        self.assertIn("4 steps: 1 LLM, 1 decision, 2 Python", dynamic)
        self.assertIn('aria-current="page">Dynamic</a>', dynamic)
        self.assertIn(">Criteria</span>", dynamic)
        self.assertIn(">Judge prompts</a>", dynamic)
        page = self.client.get("/bench/evals/grounded/").content.decode()
        self.assertIn("All dynamic criteria", page)
        self.assertIn('aria-current="page">Dynamic</a>', page)
        self.assertIn('href="/bench/dynamic-evals/?content_category=resume"', page)

    def test_goals_filter_by_journey_stage(self) -> None:
        make_goal("explore_career_paths", labels={"content_category": ["career_exploration"], "goal_type": "learn", "journey_stage": "explore"})
        make_goal("negotiate_salary", labels={"content_category": ["job_search"], "goal_type": "decide", "journey_stage": "get_the_job"})
        html = self.client.get("/bench/goals/?journey_stage=get_the_job").content.decode()
        self.assertEqual(shown_heading(html), (1, 2))
        self.assertIn("Journey stage", html)
        self.assertIn('aria-label="Remove filter Get the job"', html)

    def test_demo_items_hide_once_real_content_is_loaded(self) -> None:
        make_goal("demo_build_a_resume")
        html = self.client.get("/bench/goals/").content.decode()
        self.assertIn("Demo Build A Resume", html)
        make_goal("build_a_resume")
        html = self.client.get("/bench/goals/").content.decode()
        self.assertNotIn("Demo Build A Resume", html)
        self.assertEqual(shown_heading(html), (1, 1))

    def test_missing_label_files_still_render(self) -> None:
        make_persona("no_labels_learner")
        html = self.client.get("/bench/personas/").content.decode()
        self.assertIn("have no labels yet", html)
        self.assertEqual(shown_heading(html), (1, 1))

    def test_empty_bench_says_how_to_load(self) -> None:
        html = self.client.get("/bench/goals/").content.decode()
        self.assertIn("No goals are loaded yet.", html)


@override_settings(STORAGES=_TEST_STORAGES, JUDGE_PANEL=[{"provider": "anthropic", "model_identifier": "claude-test"}])
class BenchDetailTests(StaffClientMixin, TestCase):
    def test_unvalidated_eval_uses_the_deployment_panel(self) -> None:
        make_eval("facts", judge_body="# Facts\n\n## Criteria\n\nIgnore <transcript> tags.\n\n{{transcript}}\n")
        html = self.client.get("/bench/evals/facts/").content.decode()
        self.assertIn("Pending validation", html)
        self.assertIn("This deployment&#x27;s judge panel", html)
        self.assertIn("claude-test", html)
        self.assertIn("The conversation transcript is inserted here.", html)
        self.assertIn("Ignore &lt;transcript&gt; tags.", html)
        self.assertIn('href="#criteria"', html)
        self.assertNotIn("<h1 id=\"facts\"", html)

    def test_configured_judge_and_validation_stats(self) -> None:
        make_eval(
            "par_star",
            labels={"confidence": "moderate"},
            judge_config={"type": "majority_vote", "model": "anthropic/claude-opus-5-5", "effort": "high", "votes": 3},
            validation_stats={"cohens_kappa": 0.83, "ci_low": 0.57, "ci_high": 1.0},
            applicability_body="## Gate\n\nOnly interviews.\n\n{{transcript}}",
        )
        html = self.client.get("/bench/evals/par_star/").content.decode()
        self.assertIn("Majority vote of 3", html)
        self.assertIn("claude-opus-5-5", html)
        self.assertIn("0.83", html)
        self.assertIn("0.57 – 1.00", html)
        self.assertIn("left: 57.0%; width: 43.0%;", html)
        self.assertIn('href="#gate-gate"', html)

    def make_grounded_eval(self) -> None:
        steps = {
            "judge": {"type": "llm", "tools": [{"server": "career_pathways", "allow": ["lookup_occupation"]}]},
            "reference": {"type": "tool", "server": "career_pathways", "tool": "eval_recommended_pathways"},
        }
        make_eval(
            "grounded_next_step_recommendations",
            labels={"confidence": "not_applicable"},
            research_grounding="oaw_stars",
            judge_config={"type": "single", "model": "anthropic/claude-opus-5-5", "effort": "medium"},
            judge_body="",
            dag={"steps": steps, "verdict": {}},
        )

    def research_vocabularies(self, tool_servers: dict | None = None) -> dict:
        sources = {
            "oaw_stars": {
                "heading": "STARs studies",
                "note": "Grounded in Opportunity@Work's STARs pathway research.",
                "studies": [
                    {
                        "title": "Navigating with the STARs",
                        "subtitle": "Reimagining Equitable Pathways to Mobility",
                        "href": "https://www.opportunityatwork.org/topics/reports/navigating-with-the-stars",
                    },
                    {
                        "title": "Reach for the STARs (2026)",
                        "subtitle": "Skills and Economic Mobility in the AI Economy",
                        "href": "https://www.opportunityatwork.org/topics/reports/reach-for-the-stars",
                    },
                ],
                "position": 0,
            }
        }
        vocabularies = {"research_sources": sources}
        if tool_servers is not None:
            vocabularies["tool_servers"] = tool_servers
        return vocabularies

    def test_research_grounded_eval_shows_studies_and_mcp_tools(self) -> None:
        tool_servers = {
            "career_pathways": {
                "description": "O@W occupation pathways.",
                "tools": {
                    "lookup_occupation": "Search occupation codes.",
                    "eval_recommended_pathways": "Reference next-step list.",
                    "search_jobs": "Search for jobs.",
                },
                "position": 0,
                "tool_order": ["lookup_occupation", "eval_recommended_pathways", "search_jobs"],
            }
        }
        ContentSnapshot.objects.create(commit="3f2a91c0", vocabularies=self.research_vocabularies(tool_servers))
        self.make_grounded_eval()
        html = self.client.get("/bench/evals/grounded_next_step_recommendations/").content.decode()
        self.assertNotIn("Pending validation", html)
        self.assertIn("N/A", html)
        self.assertNotIn("search_jobs", html)
        self.assertIn("Research grounding", html)
        self.assertIn("STARs studies", html)
        self.assertIn("https://www.opportunityatwork.org/topics/reports/navigating-with-the-stars", html)
        self.assertIn("https://www.opportunityatwork.org/topics/reports/reach-for-the-stars", html)
        self.assertIn("MCP tools", html)
        self.assertIn("career_pathways", html)
        self.assertIn("O@W occupation pathways.", html)
        self.assertIn("Search occupation codes.", html)
        card = html[html.index('aria-label="MCP tools"'):]
        self.assertLess(card.index("lookup_occupation"), card.index("eval_recommended_pathways"))
        self.assertIn("claude-opus-5-5", html)

    def test_mcp_tools_card_lists_the_eval_s_tools_before_a_load_describes_them(self) -> None:
        ContentSnapshot.objects.create(commit="3f2a91c0", vocabularies=self.research_vocabularies())
        self.make_grounded_eval()
        html = self.client.get("/bench/evals/grounded_next_step_recommendations/").content.decode()
        self.assertIn("career_pathways", html)
        self.assertIn("lookup_occupation", html)
        self.assertIn("eval_recommended_pathways", html)
        self.assertNotIn("No tools listed for this server.", html)

    def test_persona_page_shows_batch_realism(self) -> None:
        persona = make_persona("graded", labels={"realism": "batch_validated_medium"})
        persona.persona_config = {"model": "anthropic/claude-sonnet-4-6", "effort": "none"}
        persona.validation_stats = {
            "method": "batch", "batch": "cb3 combined panels", "realism_score": 0.552,
            "ci_low": 0.49, "ci_high": 0.61, "n": 252, "grader_kappa": 0.12,
        }
        persona.save()

        card = bench_queries.persona_page("graded").realism
        self.assertTrue(card.validated)
        self.assertEqual((card.score_pct, card.ci_low_pct, card.ci_high_pct, card.bar_width), (55, 49, 61, 12))
        self.assertIn("“cb3 combined panels”", card.explanation)
        self.assertIn("κ 0.12", card.caution)

        html = self.client.get("/bench/personas/graded/").content.decode()
        self.assertIn("Batch validated medium", html)
        self.assertIn("anthropic/claude-sonnet-4-6", html)
        self.assertIn("49–61%", html)

    def test_persona_page_without_stats_is_pending(self) -> None:
        make_persona("ungraded", labels={"realism": "pending_validation"})
        card = bench_queries.persona_page("ungraded").realism
        self.assertFalse(card.validated)
        self.assertEqual(card.label, "Pending validation")
        self.assertIn("Pending validation", self.client.get("/bench/personas/ungraded/").content.decode())

    def test_persona_card_shows_every_attribute_as_one_row_of_pills(self) -> None:
        located = make_persona("located", labels={"career_stage": "experienced", "region": "western_africa", "engagement_style": "terse"})
        unlocated = make_persona("unlocated", labels={"career_stage": "experienced", "region": "unspecified", "engagement_style": "terse"})

        located_pills = []
        for attribute in bench_queries.persona_card(located).attributes:
            located_pills.append((attribute.dimension, attribute.label))
        self.assertEqual(
            located_pills,
            [("career_stage", "Experienced"), ("region", "Western Africa"), ("engagement_style", "Terse")],
        )
        unlocated_labels = [attribute.label for attribute in bench_queries.persona_card(unlocated).attributes]
        self.assertEqual(unlocated_labels, ["Experienced", "Terse"])

    def test_card_pills_are_colored_by_dimension_with_the_sidebar_as_legend(self) -> None:
        make_persona("abena", labels={"career_stage": "experienced", "engagement_style": "terse", "realism": "pending_validation"})
        html = self.client.get("/bench/personas/").content.decode()
        self.assertIn('title="How they engage: Terse"', html)
        self.assertIn('<span class="cb-dim-dot cb-dim-engagement_style" aria-hidden="true"></span>How they engage', html)
        self.assertNotIn("cb-dim-realism", html)

    def test_a_slug_shared_with_a_removed_row_shows_the_current_one(self) -> None:
        make_eval("facts", status="removed", judge_body="## Criteria\n\nThe old one.\n")
        make_eval("facts", judge_body="## Criteria\n\nThe current one.\n")
        html = self.client.get("/bench/evals/facts/").content.decode()
        self.assertIn("The current one.", html)
        self.assertNotIn("The old one.", html)

    def test_a_removed_eval_page_still_opens_for_older_results(self) -> None:
        make_eval("facts", status="removed")
        self.assertEqual(self.client.get("/bench/evals/facts/").status_code, 200)

    def test_unknown_slug_is_404(self) -> None:
        self.assertEqual(self.client.get("/bench/evals/missing/").status_code, 404)
        self.assertEqual(self.client.get("/bench/personas/missing/").status_code, 404)

    def test_persona_page_ranks_similar_personas_by_shared_labels(self) -> None:
        base = {"engagement_style": "terse", "career_stage": "college"}
        make_persona("subject", labels=base)
        make_persona("close_match", labels={"engagement_style": "terse", "career_stage": "college"})
        make_persona("partial_match", labels={"engagement_style": "terse", "career_stage": "senior"})
        make_persona("no_match", labels={"engagement_style": "detailed", "career_stage": "senior"})
        make_persona("draft_match", labels=base, status="proposed")

        page = bench_queries.persona_page("subject")
        self.assertEqual([card.slug for card in page.similar], ["close_match", "partial_match"])

        html = self.client.get("/bench/personas/subject/").content.decode()
        self.assertIn("<h3", html)
        self.assertIn("Personal context", html)
        self.assertIn("/bench/personas/?engagement_style=terse", html)

    def test_goal_page_lists_topic_evals_then_general_ones(self) -> None:
        make_goal("address_gaps", labels={"content_category": ["resume"], "goal_type": "learn"})
        make_eval("general_one")
        make_eval("resume_one", labels={"content_category": ["resume"]})
        make_eval("interview_one", labels={"content_category": ["interview"]})

        page = bench_queries.goal_page("address_gaps")
        self.assertEqual([card.slug for card in page.evals], ["resume_one", "general_one"])
        self.assertIn("<h3", page.prompt.html)
        self.assertNotIn("<h3>How to keep it brief</h3>", page.prompt.html)


class ConfidenceBandTests(SimpleTestCase):
    def test_bands_follow_the_content_rule(self) -> None:
        self.assertEqual(bench_queries.confidence_band(None), "pending_validation")
        self.assertEqual(bench_queries.confidence_band({"cohens_kappa": 0.9, "ci_low": 0.7}), "strong")
        self.assertEqual(bench_queries.confidence_band({"cohens_kappa": 0.6, "ci_low": 0.45}), "strong")
        self.assertEqual(bench_queries.confidence_band({"cohens_kappa": 0.59, "ci_low": 0.2}), "moderate")
        self.assertEqual(bench_queries.confidence_band({"cohens_kappa": 0.4, "ci_low": 0.1}), "moderate")
        self.assertEqual(bench_queries.confidence_band({"cohens_kappa": 0.39, "ci_low": 0.3}), "directional")
        self.assertEqual(bench_queries.confidence_band({"cohens_kappa": -0.1, "ci_low": -0.4}), "directional")
        self.assertEqual(bench_queries.confidence_band({"ci_low": 0.3}), "pending_validation")

    def test_bold_labels_become_headings(self) -> None:
        text = bench_queries.bold_labels_to_headings("**Summary:** Short.\n\n**How she writes**: Briefly.")
        self.assertEqual(text, "### Summary\n\nShort.\n\n### How she writes\n\nBriefly.")
