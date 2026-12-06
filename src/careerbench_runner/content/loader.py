"""Load content (published, proposed and candidates) from eval-persona-goal-content into Postgres.

Bench items whose folder is gone are marked removed rather than deleted; candidates are deleted.
"""
from __future__ import annotations

import logging
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import frontmatter
import yaml
from django.conf import settings
from django.db import models

from careerbench_runner.content import labels as content_labels
from careerbench_runner.content.canary import strip_canary
from careerbench_runner.content.models import (
    Candidate,
    ContentSnapshot,
    ContentStatus,
    EvalDefinition,
    GoalDefinition,
    Persona,
)
from careerbench_runner.evals.tool_servers import find_unrunnable_evals
from careerbench_runner.targets.registry import registry

logger = logging.getLogger(__name__)

SKIP_DIRS = frozenset({"_schemas", "_example"})

# Per kind: the file assigning labels to each item, keyed by folder slug under one top-level key.
LABEL_FILES = {
    "evals": "eval_labels.yml",
    "goals": "goal_labels.yml",
    "personas": "persona_labels.yml",
}

CANDIDATES_DIR = "candidates"

# Per kind: the one Markdown file in each candidates/<kind>/<slug>/ folder.
CANDIDATE_FILES = {
    "evals": "eval.md",
    "goals": "goal.md",
    "personas": "persona.md",
}


@dataclass
class LoadCounts:
    created: int = 0
    updated: int = 0
    skipped: int = 0
    deleted: int = 0
    removed: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class ContentLoadResult:
    commit: str
    branch: str = ""
    evals: LoadCounts = field(default_factory=LoadCounts)
    goals: LoadCounts = field(default_factory=LoadCounts)
    personas: LoadCounts = field(default_factory=LoadCounts)
    candidate_evals: LoadCounts = field(default_factory=LoadCounts)
    candidate_goals: LoadCounts = field(default_factory=LoadCounts)
    candidate_personas: LoadCounts = field(default_factory=LoadCounts)

    def rows(self) -> list[tuple[str, LoadCounts]]:
        """Every kind's counts with its display label, in report order."""
        return [
            ("evals", self.evals),
            ("goals", self.goals),
            ("personas", self.personas),
            ("candidate evals", self.candidate_evals),
            ("candidate goals", self.candidate_goals),
            ("candidate personas", self.candidate_personas),
        ]


def _run_git(repo: Path, *args: str) -> str:
    # Mounted content is owned by the host UID; container often runs as root,
    # which triggers git's "dubious ownership" check without safe.directory.
    result = subprocess.run(
        [
            "git",
            "-c",
            f"safe.directory={repo}",
            "-C",
            str(repo),
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _tree_hash(repo: Path, rel_path: str) -> str:
    return _run_git(repo, "rev-parse", f"HEAD:{rel_path}")


def _load_goal_refs_map(map_path: Path | None) -> dict[str, dict[str, str]]:
    """``goals: {slug: {ref_name: value}}`` → ``external_refs`` per slug, values as strings.

    The keys are the interfaces' business (each documents the ref it reads); the
    loader copies them as they are. No map (``GOAL_REFS_PATH`` empty) means every
    goal loads with empty refs; only interfaces that need an advisor-side id
    reject those goals, at submission.
    """
    if map_path is None:
        return {}
    if not map_path.exists():
        raise FileNotFoundError(f"Goal refs map not found: {map_path} (GOAL_REFS_PATH)")
    data = yaml.safe_load(map_path.read_text()) or {}
    goals = data.get("goals") or {}
    return {slug: {str(k): str(v) for k, v in (row or {}).items()} for slug, row in goals.items()}


def read_label_file(path: Path, kind: str) -> dict[str, dict[str, Any]]:
    """``{slug: {dimension: value or [values]}}``; a missing file means no labels yet, not an error."""
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    entries = data.get(kind) or {}
    return {str(slug): dict(row or {}) for slug, row in entries.items()}


def read_vocabulary(path: Path) -> dict[str, Any]:
    """The ``dimensions`` block of a ``labels.yml`` vocabulary, or empty when the file is missing."""
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    dimensions = data.get("dimensions") or {}
    # Postgres jsonb reorders object keys, so record the file's order explicitly.
    for position, spec in enumerate(dimensions.values()):
        spec["position"] = position
        spec["order"] = list(spec.get("values") or {})
    return dimensions


def read_tool_servers(path: Path) -> dict[str, Any]:
    """The ``servers`` mapping of ``tool_servers.yml``, or empty when the file is missing or malformed."""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError:
        logger.exception("Failed reading tool servers at %s", path)
        return {}
    servers = data.get("servers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return {}
    # Postgres jsonb reorders object keys, so record the file's order explicitly.
    for position, spec in enumerate(servers.values()):
        if not isinstance(spec, dict):
            continue
        spec["position"] = position
        spec["tool_order"] = list(spec.get("tools") or {})
    return servers


def read_research_sources(path: Path) -> dict[str, Any]:
    """The ``sources`` mapping of ``research_sources.yml``, or empty when the file is missing or malformed."""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError:
        logger.exception("Failed reading research sources at %s", path)
        return {}
    sources = data.get("sources") if isinstance(data, dict) else None
    if not isinstance(sources, dict):
        return {}
    # Postgres jsonb reorders object keys, so record the file's order explicitly.
    for position, spec in enumerate(sources.values()):
        if not isinstance(spec, dict):
            continue
        spec["position"] = position
    return sources


def read_applicability(path: Path) -> tuple[str, dict[str, Any]]:
    """The gate prompt and its frontmatter; the frontmatter (its own judge_config) is not part of the prompt."""
    if not path.exists():
        return "", {}
    post = frontmatter.load(path)
    return strip_canary(post.content), post.metadata


def single_prompt_problem(item_dir: Path, judge_meta: dict[str, Any], applicability_meta: dict[str, Any]) -> str | None:
    """Why a judge.md eval asks for what only an eval declared as steps can do, or None."""
    if "tools" in judge_meta or "tools" in applicability_meta:
        return "judge.md and applicability.md can't call tools; declare the eval as steps in eval.yml"
    if (item_dir / "output.schema.json").exists():
        return "a judge.md eval returns {passed, reasoning}; for an output schema, declare the eval as steps in eval.yml"
    return None


def content_status(meta: dict[str, Any]) -> str:
    if meta.get("status") == ContentStatus.PUBLISHED:
        return ContentStatus.PUBLISHED
    return ContentStatus.PROPOSED


def research_grounding_id(meta: dict[str, Any]) -> str:
    """The source id from ``research_grounding``, or empty when unset or blank."""
    value = meta.get("research_grounding")
    if not isinstance(value, str):
        return ""
    return value.strip()


def eval_labels(labels: dict[str, Any], judge_meta: dict[str, Any], applicability_path: Path) -> dict[str, Any]:
    """The eval's labels from eval_labels.yml, plus its ``confidence`` band.

    The content repo doesn't store confidence. It follows from ``research_grounding`` or from
    the ``validation_stats`` of the judge and of the applicability gate. Adding it here lets
    the Explorer filter and sort by it like any other label.
    """
    has_applicability = applicability_path.exists()
    applicability_stats = None
    if has_applicability:
        applicability_stats = frontmatter.load(applicability_path).metadata.get("validation_stats")
    confidence = content_labels.eval_confidence_band(
        judge_meta.get("validation_stats"),
        applicability_stats,
        has_applicability,
        research_grounding=research_grounding_id(judge_meta) or None,
    )
    return {**labels, "confidence": confidence}


def sync_row(
    model: type[models.Model],
    content_id: uuid.UUID,
    fields: dict[str, Any],
    commit: str,
    counts: LoadCounts,
    scope: dict[str, Any] | None = None,
) -> models.Model:
    """Create the row or update only what changed.

    ``source_commit`` moves only with a real change, so loading a newer commit doesn't touch untouched items.
    ``scope`` narrows the lookup and is set on a new row (candidates share one table across kinds).
    """
    scope = scope or {}
    existing = model.objects.filter(content_id=content_id, **scope).first()
    if existing is None:
        counts.created += 1
        return model.objects.create(content_id=content_id, source_commit=commit, **scope, **fields)
    changed = [name for name, value in fields.items() if getattr(existing, name) != value]
    if not changed:
        counts.skipped += 1
        return existing
    for name in changed:
        setattr(existing, name, fields[name])
    existing.source_commit = commit
    existing.save(update_fields=[*changed, "source_commit", "updated_at"])
    counts.updated += 1
    return existing


def mark_removed(
    model: type[models.Model], seen_ids: list[uuid.UUID], failed_slugs: list[str], commit: str, counts: LoadCounts
) -> None:
    """Mark rows whose folder is gone from the content repo as removed.

    They are kept, not deleted: transcripts and eval results point at them. A folder that
    failed to load keeps its row as it was. Rows without a content id didn't come from the repo.
    """
    stale = (
        model.objects.exclude(content_id=None)
        .exclude(content_id__in=seen_ids)
        .exclude(slug__in=failed_slugs)
        .exclude(status=ContentStatus.REMOVED)
    )
    counts.removed = stale.update(status=ContentStatus.REMOVED, source_commit=commit)


def find_unrunnable_goals(goals: list[GoalDefinition]) -> list[str]:
    """One line per goal an installed interface would refuse at job submission.

    Asks the same ``validate_goals`` hook job submission does, so the two can't disagree.
    The shipped interfaces accept every goal, so with only those installed this is empty.
    """
    problems = []
    for goal in goals:
        for interface in registry.all():
            try:
                interface.validate_goals([goal])
            except ValueError as exc:
                problems.append(f"goals/{goal.slug}: can't run on {interface.key} targets: {exc}")
    return problems


class ContentLoader:
    """Sync evals, goals and personas (published and proposed) plus their labels from a content-repo checkout."""

    def __init__(
        self,
        content_root: Path,
        goal_map_path: Path | None = None,
    ) -> None:
        self.content_root = content_root.resolve()
        configured = getattr(settings, "GOAL_REFS_PATH", "")
        self.goal_map_path = goal_map_path or (Path(configured) if configured else None)

    def load(self) -> ContentLoadResult:
        commit = _run_git(self.content_root, "rev-parse", "HEAD")
        branch = _run_git(self.content_root, "rev-parse", "--abbrev-ref", "HEAD")
        result = ContentLoadResult(commit=commit, branch=branch)
        goal_map = _load_goal_refs_map(self.goal_map_path)

        result.evals = self._load_evals(commit, self.labels_for("evals"))
        result.goals = self._load_goals(commit, goal_map, self.labels_for("goals"))
        result.personas = self._load_personas(commit, self.labels_for("personas"))
        result.candidate_evals = self.load_candidates(commit, "evals")
        result.candidate_goals = self.load_candidates(commit, "goals")
        result.candidate_personas = self.load_candidates(commit, "personas")

        vocabularies = {}
        for kind in LABEL_FILES:
            vocabularies[kind] = read_vocabulary(self.content_root / kind / "_schemas" / "content" / "labels.yml")
        # Candidate personas and goals use the bench vocabularies; candidate evals have their own themes.
        candidate_eval_vocabulary = self.content_root / CANDIDATES_DIR / "evals" / "_schemas" / "content" / "labels.yml"
        vocabularies["candidate_evals"] = read_vocabulary(candidate_eval_vocabulary)
        tool_servers_file = self.content_root / "evals" / "_schemas" / "content" / "tool_servers.yml"
        vocabularies["tool_servers"] = read_tool_servers(tool_servers_file)
        research_sources_file = self.content_root / "evals" / "_schemas" / "content" / "research_sources.yml"
        vocabularies["research_sources"] = read_research_sources(research_sources_file)
        ContentSnapshot.objects.create(commit=commit, branch=branch, vocabularies=vocabularies)
        return result

    def labels_for(self, kind: str) -> dict[str, dict[str, Any]]:
        return read_label_file(self.content_root / kind / LABEL_FILES[kind], kind)

    def _iter_item_dirs(self, kind: str) -> list[Path]:
        root = self.content_root / kind
        if not root.is_dir():
            return []
        return sorted(
            p for p in root.iterdir() if p.is_dir() and p.name not in SKIP_DIRS
        )

    def load_candidates(self, commit: str, kind: str) -> LoadCounts:
        """Sync candidates/<kind>/ and delete rows whose folder is gone (promoted or removed).

        A content commit without candidates/ loads none and isn't an error.
        """
        counts = LoadCounts()
        rel_root = f"{CANDIDATES_DIR}/{kind}"
        labels = read_label_file(self.content_root / rel_root / LABEL_FILES[kind], kind)
        seen_ids = []
        # A folder that fails to load keeps its previous row rather than vanishing from the Explorer.
        failed_slugs = []
        for item_dir in self._iter_item_dirs(rel_root):
            rel = f"{rel_root}/{item_dir.name}"
            item_path = item_dir / CANDIDATE_FILES[kind]
            if not item_path.exists():
                counts.errors.append(f"{rel}: missing {CANDIDATE_FILES[kind]}")
                failed_slugs.append(item_dir.name)
                continue
            try:
                post = frontmatter.load(item_path)
                meta = post.metadata
                content_id = uuid.UUID(str(meta["id"]))
                fields = {
                    "slug": item_dir.name,
                    "name": str(meta.get("name") or item_dir.name),
                    "description": str(meta.get("description") or ""),
                    "labels": labels.get(item_dir.name, {}),
                    "body": strip_canary(post.content),
                    "content_hash": _tree_hash(self.content_root, rel),
                }
                sync_row(Candidate, content_id, fields, commit, counts, scope={"kind": kind})
                seen_ids.append(content_id)
            except Exception as exc:
                logger.exception("Failed loading candidate %s", rel)
                counts.errors.append(f"{rel}: {exc}")
                failed_slugs.append(item_dir.name)
        stale = Candidate.objects.filter(kind=kind).exclude(content_id__in=seen_ids).exclude(slug__in=failed_slugs)
        counts.deleted, _per_model = stale.delete()
        return counts

    def _load_evals(self, commit: str, labels: dict[str, dict[str, Any]]) -> LoadCounts:
        counts = LoadCounts()
        seen_ids = []
        failed_slugs = []
        published_evals = []
        for item_dir in self._iter_item_dirs("evals"):
            judge_path = item_dir / "judge.md"
            if (item_dir / "eval.yml").exists():
                eval_definition = self._load_dag_eval(item_dir, commit, labels, counts)
                if eval_definition is None:
                    failed_slugs.append(item_dir.name)
                    continue
                seen_ids.append(eval_definition.content_id)
                if eval_definition.status == ContentStatus.PUBLISHED:
                    published_evals.append(eval_definition)
                continue
            if not judge_path.exists():
                counts.errors.append(f"evals/{item_dir.name}: missing judge.md")
                failed_slugs.append(item_dir.name)
                continue
            try:
                post = frontmatter.load(judge_path)
                meta = post.metadata
                content_id = uuid.UUID(str(meta["id"]))
                applicability_body, applicability_meta = read_applicability(item_dir / "applicability.md")
                problem = single_prompt_problem(item_dir, meta, applicability_meta)
                if problem:
                    counts.errors.append(f"evals/{item_dir.name}: {problem}")
                    failed_slugs.append(item_dir.name)
                    continue
                fields = {
                    "slug": item_dir.name,
                    "name": str(meta.get("name") or item_dir.name),
                    "description": str(meta.get("description") or ""),
                    "status": content_status(meta),
                    "labels": eval_labels(labels.get(item_dir.name, {}), meta, item_dir / "applicability.md"),
                    "judge_config": meta.get("judge_config"),
                    "validation_stats": meta.get("validation_stats"),
                    "research_grounding": research_grounding_id(meta),
                    "judge_body": strip_canary(post.content),
                    "applicability_body": applicability_body,
                    "applicability_judge_config": applicability_meta.get("judge_config"),
                    "dag": None,
                    "content_hash": _tree_hash(self.content_root, f"evals/{item_dir.name}"),
                }
                eval_definition = sync_row(EvalDefinition, content_id, fields, commit, counts)
                seen_ids.append(content_id)
                if eval_definition.status == ContentStatus.PUBLISHED:
                    published_evals.append(eval_definition)
            except Exception as exc:
                logger.exception("Failed loading eval %s", item_dir.name)
                counts.errors.append(f"evals/{item_dir.name}: {exc}")
                failed_slugs.append(item_dir.name)
        mark_removed(EvalDefinition, seen_ids, failed_slugs, commit, counts)
        counts.warnings.extend(find_unrunnable_evals(published_evals))
        return counts

    def _load_dag_eval(self, item_dir: Path, commit: str, labels: dict[str, dict[str, Any]], counts: LoadCounts):
        """An eval declared as steps: eval.yml plus the files its steps name, inlined into ``dag``."""
        from careerbench_runner.evals.dag.spec import read_spec

        try:
            meta, spec = read_spec(item_dir)
            content_id = uuid.UUID(str(meta["id"]))
            fields = {
                "slug": item_dir.name,
                "name": str(meta.get("name") or item_dir.name),
                "description": str(meta.get("description") or ""),
                "status": content_status(meta),
                "labels": eval_labels(labels.get(item_dir.name, {}), meta, item_dir / "applicability.md"),
                "judge_config": meta.get("judge_config"),
                "validation_stats": meta.get("validation_stats"),
                "research_grounding": research_grounding_id(meta),
                "judge_body": "",
                "applicability_body": "",
                "applicability_judge_config": None,
                "dag": spec,
                "content_hash": _tree_hash(self.content_root, f"evals/{item_dir.name}"),
            }
            return sync_row(EvalDefinition, content_id, fields, commit, counts)
        except Exception as exc:
            logger.exception("Failed loading eval %s", item_dir.name)
            counts.errors.append(f"evals/{item_dir.name}: {exc}")
            return None

    def _load_goals(
        self, commit: str, goal_map: dict[str, dict[str, str]], labels: dict[str, dict[str, Any]]
    ) -> LoadCounts:
        counts = LoadCounts()
        published_goals = []
        seen_ids = []
        failed_slugs = []
        for item_dir in self._iter_item_dirs("goals"):
            goal_path = item_dir / "goal.md"
            if not goal_path.exists():
                counts.errors.append(f"goals/{item_dir.name}: missing goal.md")
                failed_slugs.append(item_dir.name)
                continue
            try:
                post = frontmatter.load(goal_path)
                meta = post.metadata
                slug = item_dir.name
                content_id = uuid.UUID(str(meta["id"]))
                fields = {
                    "slug": slug,
                    "name": str(meta.get("name") or slug),
                    "description": str(meta.get("description") or ""),
                    "status": content_status(meta),
                    "labels": labels.get(slug, {}),
                    "body": strip_canary(post.content),
                    "external_refs": goal_map.get(slug) or {},
                    "content_hash": _tree_hash(self.content_root, f"goals/{slug}"),
                }
                goal = sync_row(GoalDefinition, content_id, fields, commit, counts)
                seen_ids.append(content_id)
                if goal.status == ContentStatus.PUBLISHED:
                    published_goals.append(goal)
            except Exception as exc:
                logger.exception("Failed loading goal %s", item_dir.name)
                counts.errors.append(f"goals/{item_dir.name}: {exc}")
                failed_slugs.append(item_dir.name)
        mark_removed(GoalDefinition, seen_ids, failed_slugs, commit, counts)
        counts.warnings.extend(find_unrunnable_goals(published_goals))
        return counts

    def _load_personas(self, commit: str, labels: dict[str, dict[str, Any]]) -> LoadCounts:
        counts = LoadCounts()
        seen_ids = []
        failed_slugs = []
        for item_dir in self._iter_item_dirs("personas"):
            persona_path = item_dir / "persona.md"
            if not persona_path.exists():
                counts.errors.append(f"personas/{item_dir.name}: missing persona.md")
                failed_slugs.append(item_dir.name)
                continue
            try:
                post = frontmatter.load(persona_path)
                meta = post.metadata
                content_id = uuid.UUID(str(meta["id"]))
                fields = {
                    "slug": item_dir.name,
                    "name": str(meta.get("name") or ""),
                    "description": str(meta.get("description") or ""),
                    "status": content_status(meta),
                    "labels": labels.get(item_dir.name, {}),
                    "persona_config": meta.get("persona_config"),
                    "validation_stats": meta.get("validation_stats"),
                    "user_persona": strip_canary(post.content),
                    "content_hash": _tree_hash(self.content_root, f"personas/{item_dir.name}"),
                }
                sync_row(Persona, content_id, fields, commit, counts)
                seen_ids.append(content_id)
            except Exception as exc:
                logger.exception("Failed loading persona %s", item_dir.name)
                counts.errors.append(f"personas/{item_dir.name}: {exc}")
                failed_slugs.append(item_dir.name)
        mark_removed(Persona, seen_ids, failed_slugs, commit, counts)
        return counts
