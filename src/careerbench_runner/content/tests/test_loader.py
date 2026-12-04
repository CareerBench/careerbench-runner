"""Content loader: goal refs, labels, drafts, judge_config, eval tools and label vocabularies."""
from __future__ import annotations

import subprocess
import tempfile
import uuid
from collections.abc import Sequence
from pathlib import Path

from django.test import TestCase, override_settings

from careerbench_runner.content.loader import ContentLoader
from careerbench_runner.content.models import (
    Candidate,
    ContentSnapshot,
    ContentStatus,
    EvalDefinition,
    GoalDefinition,
    Persona,
)
from careerbench_runner.targets.interfaces.echo.session import EchoSession
from careerbench_runner.targets.protocol import TargetSession
from careerbench_runner.targets.registry import TargetInterface, registry


class NeedsExternalId(TargetInterface):
    """An advisor that starts each conversation from its own id for the goal."""

    key = "needs_ref"

    def session_class(self) -> type[TargetSession]:
        return EchoSession

    def validate_goals(self, goals: Sequence[GoalDefinition]) -> None:
        for goal in goals:
            if "external_id" not in goal.external_refs:
                raise ValueError(f"no external_id for {goal.slug}")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    )


class GoalLoaderTests(TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mapped_id, self.unmapped_id = uuid.uuid4(), uuid.uuid4()
        self.ref = uuid.uuid4()
        for slug, cid in (("mapped_goal", self.mapped_id), ("unmapped_goal", self.unmapped_id)):
            d = self.root / "goals" / slug
            d.mkdir(parents=True)
            (d / "goal.md").write_text(
                f"---\nid: {cid}\nname: {slug}\nstatus: published\n---\nDo the thing.\n"
            )
        self.map_path = self.root / "goal_refs.yaml"
        self.map_path.write_text(f"goals:\n  mapped_goal:\n    external_id: {self.ref}\n")
        _git(self.root, "init", "-q")
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", "content")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_no_map_configured_loads_every_goal_with_empty_refs(self) -> None:
        with self.settings(GOAL_REFS_PATH=""):
            result = ContentLoader(self.root).load()
        self.assertEqual(result.goals.errors, [])
        self.assertEqual(result.goals.created, 2)
        self.assertTrue(all(g.external_refs == {} for g in GoalDefinition.objects.all()))

    def test_configured_map_that_is_absent_is_an_error(self) -> None:
        with self.assertRaises(FileNotFoundError):
            ContentLoader(self.root, goal_map_path=self.root / "absent.yaml").load()

    def test_unmapped_goals_raise_no_warning_when_every_interface_runs_them(self) -> None:
        result = ContentLoader(self.root, goal_map_path=self.map_path).load()
        self.assertEqual(result.goals.errors, [])
        self.assertEqual(result.goals.created, 2)
        self.assertEqual(result.goals.warnings, [])
        mapped = GoalDefinition.objects.get(content_id=self.mapped_id)
        unmapped = GoalDefinition.objects.get(content_id=self.unmapped_id)
        self.assertEqual(mapped.external_refs, {"external_id": str(self.ref)})
        self.assertEqual(unmapped.external_refs, {})
        self.assertEqual(unmapped.status, "published")

    def test_an_interface_that_needs_a_ref_is_warned_about_each_unmapped_goal(self) -> None:
        registry.register(NeedsExternalId)
        self.addCleanup(registry.unregister, NeedsExternalId.key)
        for load in ("first", "unchanged reload"):
            with self.subTest(load=load):
                result = ContentLoader(self.root, goal_map_path=self.map_path).load()
                self.assertEqual(
                    result.goals.warnings,
                    ["goals/unmapped_goal: can't run on needs_ref targets: no external_id for unmapped_goal"],
                )

    def test_a_map_only_change_updates_the_refs_of_unchanged_goals(self) -> None:
        ContentLoader(self.root, goal_map_path=self.map_path).load()
        new_ref = uuid.uuid4()
        self.map_path.write_text(f"goals:\n  mapped_goal:\n    external_id: {new_ref}\n")
        result = ContentLoader(self.root, goal_map_path=self.map_path).load()
        self.assertEqual((result.goals.updated, result.goals.skipped, result.goals.errors), (1, 1, []))
        mapped = GoalDefinition.objects.get(content_id=self.mapped_id)
        self.assertEqual(mapped.external_refs, {"external_id": str(new_ref)})


EVAL_JUDGE = """---
id: {content_id}
name: {name}
status: {status}
judge_config:
  type: majority_vote
  model: anthropic/claude-opus-4-6
  votes: 3
  effort: high
---
Did the advisor do the thing?
"""

EVAL_LABELS = """evals:
  published_eval:
    priority: critical
    skill_area: [job_search, networking]
"""

EVAL_VOCABULARY = """dimensions:
  skill_area:
    values:
      job_search: {}
      networking: {}
  priority:
    values:
      critical: {}
      core: {}
"""


class LabelsDraftsAndJudgeConfigLoaderTests(TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.published_id, self.draft_id, self.persona_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        for slug, cid, status in (("published_eval", self.published_id, "published"), ("draft_eval", self.draft_id, "proposed")):
            eval_dir = self.root / "evals" / slug
            eval_dir.mkdir(parents=True)
            (eval_dir / "judge.md").write_text(EVAL_JUDGE.format(content_id=cid, name=slug, status=status))
        (self.root / "evals" / "eval_labels.yml").write_text(EVAL_LABELS)
        schema_dir = self.root / "evals" / "_schemas" / "content"
        schema_dir.mkdir(parents=True)
        (schema_dir / "labels.yml").write_text(EVAL_VOCABULARY)
        persona_dir = self.root / "personas" / "career_changer"
        persona_dir.mkdir(parents=True)
        (persona_dir / "persona.md").write_text(f"---\nid: {self.persona_id}\nstatus: published\n---\nA career changer.\n")
        _git(self.root, "init", "-q")
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", "content")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_labels_status_and_judge_config_are_stored(self) -> None:
        result = ContentLoader(self.root).load()
        self.assertEqual(result.evals.errors, [])
        published = EvalDefinition.objects.get(content_id=self.published_id)
        draft = EvalDefinition.objects.get(content_id=self.draft_id)
        self.assertEqual(published.status, ContentStatus.PUBLISHED)
        self.assertEqual(draft.status, ContentStatus.PROPOSED)
        self.assertEqual(
            published.labels,
            {"priority": "critical", "skill_area": ["job_search", "networking"], "confidence": "pending_validation"},
        )
        self.assertEqual(draft.labels, {"confidence": "pending_validation"})
        self.assertEqual(
            published.judge_config,
            {"type": "majority_vote", "model": "anthropic/claude-opus-4-6", "votes": 3, "effort": "high"},
        )

    def test_a_missing_label_file_means_no_labels_not_an_error(self) -> None:
        result = ContentLoader(self.root).load()
        self.assertEqual(result.personas.errors, [])
        persona = Persona.objects.get(content_id=self.persona_id)
        self.assertEqual(persona.labels, {})

    def test_the_vocabulary_keeps_the_file_order(self) -> None:
        ContentLoader(self.root).load()
        snapshot = ContentSnapshot.objects.latest("loaded_at")
        skill_area = snapshot.vocabularies["evals"]["skill_area"]
        self.assertEqual(skill_area["position"], 0)
        self.assertEqual(skill_area["order"], ["job_search", "networking"])
        self.assertEqual(snapshot.vocabularies["personas"], {})

    def test_a_content_commit_without_candidates_loads_none(self) -> None:
        result = ContentLoader(self.root).load()
        self.assertEqual(result.candidate_evals.errors, [])
        self.assertEqual(result.candidate_evals.created, 0)
        self.assertFalse(Candidate.objects.exists())
        snapshot = ContentSnapshot.objects.latest("loaded_at")
        self.assertEqual(snapshot.vocabularies["candidate_evals"], {})

    def test_the_tool_servers_are_stored_in_the_file_order(self) -> None:
        (self.root / "evals" / "_schemas" / "content" / "tool_servers.yml").write_text(TOOL_SERVERS)
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", "tool servers")
        ContentLoader(self.root).load()
        snapshot = ContentSnapshot.objects.latest("loaded_at")
        servers = snapshot.vocabularies["tool_servers"]
        self.assertEqual(servers["career_pathways"]["position"], 0)
        self.assertEqual(servers["job_board"]["position"], 1)
        self.assertEqual(servers["career_pathways"]["default_url"], "https://mcp.example.org/")
        self.assertEqual(servers["career_pathways"]["tool_order"], ["lookup_occupation", "eval_recommended_pathways"])
        self.assertEqual(servers["career_pathways"]["tools"]["lookup_occupation"], "Search occupation codes.")

    def test_a_content_commit_without_tool_servers_stores_none(self) -> None:
        ContentLoader(self.root).load()
        snapshot = ContentSnapshot.objects.latest("loaded_at")
        self.assertEqual(snapshot.vocabularies["tool_servers"], {})

    def test_the_research_sources_are_stored_in_the_file_order(self) -> None:
        (self.root / "evals" / "_schemas" / "content" / "research_sources.yml").write_text(RESEARCH_SOURCES)
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", "research sources")
        ContentLoader(self.root).load()
        snapshot = ContentSnapshot.objects.latest("loaded_at")
        sources = snapshot.vocabularies["research_sources"]
        self.assertEqual(sources["oaw_stars"]["position"], 0)
        self.assertEqual(sources["partner_b"]["position"], 1)
        self.assertEqual(sources["oaw_stars"]["heading"], "STARs studies")
        self.assertEqual(
            sources["oaw_stars"]["studies"][0]["href"],
            "https://www.opportunityatwork.org/topics/reports/navigating-with-the-stars",
        )

    def test_a_content_commit_without_research_sources_stores_none(self) -> None:
        ContentLoader(self.root).load()
        snapshot = ContentSnapshot.objects.latest("loaded_at")
        self.assertEqual(snapshot.vocabularies["research_sources"], {})


TOOL_SERVERS = """servers:
  career_pathways:
    description: O@W occupation pathways.
    default_url: https://mcp.example.org/
    tools:
      lookup_occupation: Search occupation codes.
      eval_recommended_pathways: Reference next-step list.
  job_board:
    description: Job listings.
    tools:
      search_jobs: Search for jobs.
"""


RESEARCH_SOURCES = """sources:
  oaw_stars:
    heading: STARs studies
    note: Grounded in Opportunity@Work's STARs pathway research.
    studies:
      - title: Navigating with the STARs
        subtitle: Reimagining Equitable Pathways to Mobility
        href: https://www.opportunityatwork.org/topics/reports/navigating-with-the-stars
  partner_b:
    heading: Partner B studies
    note: Another partner's research.
    studies:
      - title: A study
        href: https://example.org/study
"""


CANDIDATE_THEMES = """dimensions:
  theme:
    description: The coaching behaviors the candidate eval is about.
    multiple: true
    values:
      clarify:
        label: Asks clarifying questions / gathers context
        description: Asks for missing context.
      tone:
        label: Empathy, encouragement and non-judgement
        description: Acknowledges feelings.
"""


def _judge_with_stats(slug: str, kappa: float | None) -> str:
    stats = "" if kappa is None else f"validation_stats:\n  cohens_kappa: {kappa}\n  ci_low: -1.0\n  ci_high: 1.0\n"
    return f"---\nid: {uuid.uuid4()}\nname: {slug}\nstatus: published\n{stats}---\nDid the advisor do the thing?\n"


class EvalConfidenceLoaderTests(TestCase):
    """Each eval gets a confidence band: its judge's, lowered to its applicability gate's."""

    # slug: (judge kappa, gate kappa or "none" for a gate with no stats, or absent for no gate)
    EVALS = {
        "no_gate": (0.8, None),
        "boundary": (0.6, None),
        "gate_lowers": (0.8, 0.5),
        "gate_higher": (0.45, 0.9),
        "negative_gate": (0.7, -0.19),
        "gate_unvalidated": (0.8, "none"),
    }

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for slug, (judge_kappa, gate_kappa) in self.EVALS.items():
            eval_dir = self.root / "evals" / slug
            eval_dir.mkdir(parents=True)
            (eval_dir / "judge.md").write_text(_judge_with_stats(slug, judge_kappa))
            if gate_kappa is not None:
                gate_stats = "" if gate_kappa == "none" else (
                    f"validation_stats:\n  cohens_kappa: {gate_kappa}\n  ci_low: -1.0\n  ci_high: 1.0\n"
                )
                (eval_dir / "applicability.md").write_text(f"---\n{gate_stats}---\nDoes the eval apply?\n")
        # An old content checkout may still store a confidence label; the computed band wins.
        (self.root / "evals" / "eval_labels.yml").write_text("evals:\n  no_gate:\n    confidence: low\n")
        _git(self.root, "init", "-q")
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", "content")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_confidence_is_the_lower_of_judge_and_gate(self) -> None:
        result = ContentLoader(self.root).load()
        self.assertEqual(result.evals.errors, [])
        bands = {row.slug: row.labels["confidence"] for row in EvalDefinition.objects.all()}
        self.assertEqual(
            bands,
            {
                "no_gate": "strong",
                "boundary": "strong",
                "gate_lowers": "moderate",
                "gate_higher": "moderate",
                "negative_gate": "directional",
                "gate_unvalidated": "pending_validation",
            },
        )


class ResearchGroundingLoaderTests(TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        eval_dir = self.root / "evals" / "grounded"
        eval_dir.mkdir(parents=True)
        (eval_dir / "judge.md").write_text(
            f"---\nid: {uuid.uuid4()}\nname: Grounded\nstatus: published\n"
            "research_grounding: oaw_stars\n---\nDid the advisor do the thing?\n"
        )
        schemas = self.root / "evals" / "_schemas" / "content"
        schemas.mkdir(parents=True)
        (schemas / "research_sources.yml").write_text(RESEARCH_SOURCES)
        _git(self.root, "init", "-q")
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", "content")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_research_grounding_sets_not_applicable_confidence(self) -> None:
        result = ContentLoader(self.root).load()
        self.assertEqual(result.evals.errors, [])
        row = EvalDefinition.objects.get(slug="grounded")
        self.assertEqual(row.research_grounding, "oaw_stars")
        self.assertEqual(row.labels["confidence"], "not_applicable")


class CandidateLoaderTests(TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bench_goal_id = uuid.uuid4()
        self.eval_id, self.persona_id, self.goal_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

        bench_goal = self.root / "goals" / "bench_goal"
        bench_goal.mkdir(parents=True)
        (bench_goal / "goal.md").write_text(f"---\nid: {self.bench_goal_id}\nname: Bench goal\nstatus: published\n---\nDo it.\n")

        candidates = self.root / "candidates"
        self.write_candidate("evals", "asks_field_first", "eval.md", self.eval_id, "Asks field first", "A good response asks.")
        self.write_candidate("personas", "appalachian_aspiring_welder", "persona.md", self.persona_id, "Cody", "**Summary**: Cody.")
        self.write_candidate("goals", "start_a_welding_career", "goal.md", self.goal_id, "Start a welding career", "**Scenario**: Weld.")
        (candidates / "evals" / "eval_labels.yml").write_text("evals:\n  asks_field_first:\n    theme: [clarify, tone]\n")
        (candidates / "personas" / "persona_labels.yml").write_text(
            "personas:\n  appalachian_aspiring_welder:\n    career_stage: early_career\n"
        )
        theme_dir = candidates / "evals" / "_schemas" / "content"
        theme_dir.mkdir(parents=True)
        (theme_dir / "labels.yml").write_text(CANDIDATE_THEMES)
        (candidates / "evals" / "_example").mkdir()
        _git(self.root, "init", "-q")
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", "content")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_candidate(self, kind: str, slug: str, filename: str, content_id: uuid.UUID, name: str, body: str) -> None:
        folder = self.root / "candidates" / kind / slug
        folder.mkdir(parents=True)
        (folder / filename).write_text(f"---\nid: {content_id}\nname: {name}\ndescription: About {name}.\n---\n\n{body}\n")

    def test_candidates_load_with_their_labels_and_body(self) -> None:
        result = ContentLoader(self.root).load()
        for _label, counts in result.rows():
            self.assertEqual(counts.errors, [])
        self.assertEqual(
            (result.candidate_evals.created, result.candidate_personas.created, result.candidate_goals.created), (1, 1, 1)
        )
        candidate_eval = Candidate.objects.get(kind="evals")
        self.assertEqual(candidate_eval.content_id, self.eval_id)
        self.assertEqual(candidate_eval.slug, "asks_field_first")
        self.assertEqual(candidate_eval.description, "About Asks field first.")
        self.assertEqual(candidate_eval.body, "A good response asks.")
        self.assertEqual(candidate_eval.labels, {"theme": ["clarify", "tone"]})
        persona = Candidate.objects.get(kind="personas")
        self.assertEqual(persona.labels, {"career_stage": "early_career"})
        goal = Candidate.objects.get(kind="goals")
        self.assertEqual(goal.labels, {})

    def test_candidates_never_land_in_the_bench_tables(self) -> None:
        ContentLoader(self.root).load()
        self.assertEqual(list(GoalDefinition.objects.values_list("content_id", flat=True)), [self.bench_goal_id])
        self.assertFalse(EvalDefinition.objects.exists())
        self.assertFalse(Persona.objects.exists())

    def test_the_theme_vocabulary_is_stored_with_names_and_definitions(self) -> None:
        ContentLoader(self.root).load()
        snapshot = ContentSnapshot.objects.latest("loaded_at")
        theme = snapshot.vocabularies["candidate_evals"]["theme"]
        self.assertEqual(theme["order"], ["clarify", "tone"])
        self.assertEqual(theme["values"]["clarify"]["label"], "Asks clarifying questions / gathers context")

    def test_a_removed_folder_deletes_its_row_and_a_reload_skips_the_rest(self) -> None:
        ContentLoader(self.root).load()
        _git(self.root, "rm", "-q", "-r", "candidates/goals/start_a_welding_career")
        _git(self.root, "commit", "-q", "-m", "promote the goal")
        result = ContentLoader(self.root).load()
        self.assertEqual(result.candidate_goals.deleted, 1)
        self.assertEqual(result.candidate_evals.skipped, 1)
        self.assertFalse(Candidate.objects.filter(kind="goals").exists())
        self.assertTrue(Candidate.objects.filter(kind="evals").exists())

    def test_a_folder_that_fails_to_load_keeps_its_previous_row(self) -> None:
        ContentLoader(self.root).load()
        broken = self.root / "candidates" / "personas" / "appalachian_aspiring_welder" / "persona.md"
        broken.write_text("---\nid: not-a-uuid\nname: Cody\n---\nBody.\n")
        _git(self.root, "commit", "-q", "-am", "break it")
        result = ContentLoader(self.root).load()
        self.assertEqual(len(result.candidate_personas.errors), 1)
        self.assertEqual(result.candidate_personas.deleted, 0)
        self.assertTrue(Candidate.objects.filter(kind="personas", content_id=self.persona_id).exists())


class RemovedBenchItemLoaderTests(TestCase):
    """A bench folder deleted from the content repo leaves its row (results point at it) marked removed."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ids = {kind: (uuid.uuid4(), uuid.uuid4()) for kind in ("evals", "goals", "personas")}
        for kind, filename in (("evals", "judge.md"), ("goals", "goal.md"), ("personas", "persona.md")):
            for slug, content_id in zip(("kept", "dropped"), self.ids[kind]):
                folder = self.root / kind / slug
                folder.mkdir(parents=True)
                (folder / filename).write_text(f"---\nid: {content_id}\nname: {slug}\nstatus: published\n---\nBody.\n")
        _git(self.root, "init", "-q")
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", "content")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def remove_dropped_folders(self) -> None:
        for kind in self.ids:
            _git(self.root, "rm", "-q", "-r", f"{kind}/dropped")
        _git(self.root, "commit", "-q", "-m", "remove")

    def test_a_removed_folder_marks_its_row_removed_and_keeps_it(self) -> None:
        ContentLoader(self.root).load()
        self.remove_dropped_folders()
        result = ContentLoader(self.root).load()
        for model, kind, counts in (
            (EvalDefinition, "evals", result.evals),
            (GoalDefinition, "goals", result.goals),
            (Persona, "personas", result.personas),
        ):
            with self.subTest(kind=kind):
                kept_id, dropped_id = self.ids[kind]
                self.assertEqual((counts.removed, counts.skipped, counts.errors), (1, 1, []))
                self.assertEqual(model.objects.get(content_id=dropped_id).status, ContentStatus.REMOVED)
                self.assertEqual(model.objects.get(content_id=kept_id).status, ContentStatus.PUBLISHED)

    def test_a_reload_does_not_count_an_already_removed_row_again(self) -> None:
        ContentLoader(self.root).load()
        self.remove_dropped_folders()
        ContentLoader(self.root).load()
        result = ContentLoader(self.root).load()
        self.assertEqual(result.evals.removed, 0)

    def test_a_folder_that_comes_back_takes_its_status_from_the_repo_again(self) -> None:
        ContentLoader(self.root).load()
        self.remove_dropped_folders()
        ContentLoader(self.root).load()
        _git(self.root, "revert", "--no-edit", "HEAD")
        result = ContentLoader(self.root).load()
        self.assertEqual(result.evals.updated, 1)
        self.assertEqual(EvalDefinition.objects.get(content_id=self.ids["evals"][1]).status, ContentStatus.PUBLISHED)

    def test_a_folder_that_fails_to_load_is_not_marked_removed(self) -> None:
        ContentLoader(self.root).load()
        (self.root / "evals" / "dropped" / "judge.md").write_text("---\nid: not-a-uuid\nname: dropped\n---\nBody.\n")
        _git(self.root, "commit", "-q", "-am", "break it")
        result = ContentLoader(self.root).load()
        self.assertEqual((result.evals.removed, len(result.evals.errors)), (0, 1))
        self.assertEqual(EvalDefinition.objects.get(content_id=self.ids["evals"][1]).status, ContentStatus.PUBLISHED)

    def test_personas_created_without_bench_content_are_left_alone(self) -> None:
        api_persona = Persona.objects.create(user_persona="A learner.")
        ContentLoader(self.root).load()
        api_persona.refresh_from_db()
        self.assertEqual(api_persona.status, ContentStatus.PUBLISHED)


TOOL_JUDGE = """---
id: {content_id}
name: Grounded
status: published
tools:
  - server: occupation_reference
    allow: [find_occupation, related_occupations]
---
Grade each recommendation against the reference list.
"""

TOOL_GATE = """---
tools:
  - server: occupation_reference
    allow: [find_occupation]
---
Does the user have a job the reference data covers?
"""


class SinglePromptEvalLoaderTests(TestCase):
    """A judge.md eval returns {passed, reasoning}; calling tools or an output schema needs eval.yml."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.grounded_id, self.plain_id = uuid.uuid4(), uuid.uuid4()
        grounded = self.root / "evals" / "grounded"
        grounded.mkdir(parents=True)
        (grounded / "judge.md").write_text(TOOL_JUDGE.format(content_id=self.grounded_id))
        plain = self.root / "evals" / "plain"
        plain.mkdir(parents=True)
        (plain / "judge.md").write_text(EVAL_JUDGE.format(content_id=self.plain_id, name="plain", status="published"))
        (plain / "applicability.md").write_text("Is it about a resume?\n")
        _git(self.root, "init", "-q")
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", "content")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_a_judge_with_tools_is_an_error_and_the_rest_load(self) -> None:
        result = ContentLoader(self.root).load()
        self.assertEqual(len(result.evals.errors), 1)
        self.assertIn("evals/grounded", result.evals.errors[0])
        self.assertIn("eval.yml", result.evals.errors[0])
        self.assertFalse(EvalDefinition.objects.filter(content_id=self.grounded_id).exists())
        self.assertEqual(EvalDefinition.objects.get(content_id=self.plain_id).applicability_body, "Is it about a resume?")

    def test_a_gate_with_tools_is_an_error(self) -> None:
        (self.root / "evals" / "plain" / "applicability.md").write_text(TOOL_GATE)
        _git(self.root, "commit", "-qam", "gate tools")
        errors = ContentLoader(self.root).load().evals.errors
        self.assertTrue(any("evals/plain" in error and "tools" in error for error in errors))

    def test_an_output_schema_is_an_error(self) -> None:
        (self.root / "evals" / "plain" / "output.schema.json").write_text('{"type": "object"}')
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", "schema")
        errors = ContentLoader(self.root).load().evals.errors
        self.assertTrue(any("evals/plain" in error and "output schema" in error for error in errors))


DAG_EVAL_YML = """id: {content_id}
name: Stepped
description: An eval declared as steps.
status: published
judge_config: {{type: single, model: anthropic/claude-opus-4-6, effort: medium}}
steps:
  extract:
    type: llm
    prompt: prompts/extract.md
    tools:
      - server: occupation_reference
        allow: [find_occupation]
    output: output_schemas/extract.json
  score:
    type: python
    needs: [extract]
    input: {{items: steps.extract.output.items}}
    function: functions/score.py:score
    output: output_schemas/score.json
verdict:
  passed: steps.score.output.passed
  reasoning: steps.score.output.rule
"""


class DagEvalLoaderTests(TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.content_id = uuid.uuid4()
        folder = self.root / "evals" / "stepped"
        for sub in ("prompts", "functions", "output_schemas"):
            (folder / sub).mkdir(parents=True)
        (folder / "eval.yml").write_text(DAG_EVAL_YML.format(content_id=self.content_id))
        (folder / "prompts" / "extract.md").write_text("List the items.\n\n{{transcript}}\n")
        (folder / "functions" / "score.py").write_text("def score(input):\n    return {'passed': True, 'rule': 'ok'}\n")
        (folder / "output_schemas" / "extract.json").write_text('{"type": "object"}')
        (folder / "output_schemas" / "score.json").write_text('{"type": "object"}')
        _git(self.root, "init", "-q")
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", "content")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @override_settings(JUDGE_TOOL_SERVERS={"occupation_reference": {"url": "https://mcp.example.org/", "authorization_token": "t"}})
    def test_an_eval_yml_is_stored_with_its_files_inlined(self) -> None:
        result = ContentLoader(self.root).load()
        self.assertEqual((result.evals.errors, result.evals.warnings), ([], []))
        stepped = EvalDefinition.objects.get(content_id=self.content_id)
        self.assertEqual((stepped.name, stepped.status, stepped.judge_body), ("Stepped", ContentStatus.PUBLISHED, ""))
        self.assertEqual(stepped.judge_config["model"], "anthropic/claude-opus-4-6")
        self.assertEqual(stepped.dag["steps"]["extract"]["prompt"], "List the items.\n\n{{transcript}}\n")
        self.assertEqual(stepped.dag["steps"]["score"]["function"]["name"], "score")
        self.assertEqual(stepped.dag["verdict"]["passed"], "steps.score.output.passed")

    @override_settings(JUDGE_TOOL_SERVERS={})
    def test_an_unbound_server_in_a_step_is_a_warning(self) -> None:
        result = ContentLoader(self.root).load()
        self.assertIn("occupation_reference", result.evals.warnings[0])

    def test_a_broken_eval_yml_is_an_error_not_a_crash(self) -> None:
        (self.root / "evals" / "stepped" / "eval.yml").write_text(
            DAG_EVAL_YML.format(content_id=self.content_id).replace("needs: [extract]", "needs: [missing]"))
        _git(self.root, "commit", "-qam", "break")
        result = ContentLoader(self.root).load()
        self.assertIn("missing", result.evals.errors[0])
