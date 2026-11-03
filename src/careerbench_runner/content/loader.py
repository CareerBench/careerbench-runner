"""Load published content from eval-persona-goal-content into Postgres."""
from __future__ import annotations

import logging
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import frontmatter
import yaml
from django.conf import settings

from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.content.models import GoalDefinition, Persona
from careerbench_runner.targets.registry import registry

logger = logging.getLogger(__name__)

SKIP_DIRS = frozenset({"_schemas", "_example"})


@dataclass
class LoadCounts:
    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class ContentLoadResult:
    commit: str
    evals: LoadCounts = field(default_factory=LoadCounts)
    goals: LoadCounts = field(default_factory=LoadCounts)
    personas: LoadCounts = field(default_factory=LoadCounts)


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
    """Sync published evals, goals, and personas from a content-repo checkout."""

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
        result = ContentLoadResult(commit=commit)
        goal_map = _load_goal_refs_map(self.goal_map_path)

        result.evals = self._load_evals(commit)
        result.goals = self._load_goals(commit, goal_map)
        result.personas = self._load_personas(commit)
        return result

    def _iter_item_dirs(self, kind: str) -> list[Path]:
        root = self.content_root / kind
        if not root.is_dir():
            return []
        return sorted(
            p for p in root.iterdir() if p.is_dir() and p.name not in SKIP_DIRS
        )

    def _load_evals(self, commit: str) -> LoadCounts:
        counts = LoadCounts()
        for item_dir in self._iter_item_dirs("evals"):
            judge_path = item_dir / "judge.md"
            if not judge_path.exists():
                counts.errors.append(f"evals/{item_dir.name}: missing judge.md")
                continue
            try:
                post = frontmatter.load(judge_path)
                meta = post.metadata
                if meta.get("status") != "published":
                    counts.skipped += 1
                    continue
                content_id = uuid.UUID(str(meta["id"]))
                tree = _tree_hash(self.content_root, f"evals/{item_dir.name}")
                applicability = ""
                app_path = item_dir / "applicability.md"
                if app_path.exists():
                    applicability = app_path.read_text().strip()

                existing = EvalDefinition.objects.filter(content_id=content_id).first()
                if existing and existing.content_hash == tree:
                    counts.skipped += 1
                    continue

                fields = {
                    "slug": item_dir.name,
                    "name": str(meta.get("name") or item_dir.name),
                    "description": str(meta.get("description") or ""),
                    "status": "published",
                    "judge_body": post.content.strip(),
                    "applicability_body": applicability,
                    "content_hash": tree,
                    "source_commit": commit,
                }
                if existing:
                    for k, v in fields.items():
                        setattr(existing, k, v)
                    existing.save()
                    counts.updated += 1
                else:
                    EvalDefinition.objects.create(content_id=content_id, **fields)
                    counts.created += 1
            except Exception as exc:
                logger.exception("Failed loading eval %s", item_dir.name)
                counts.errors.append(f"evals/{item_dir.name}: {exc}")
        return counts

    def _load_goals(self, commit: str, goal_map: dict[str, dict[str, str]]) -> LoadCounts:
        counts = LoadCounts()
        published_goals = []
        for item_dir in self._iter_item_dirs("goals"):
            goal_path = item_dir / "goal.md"
            if not goal_path.exists():
                counts.errors.append(f"goals/{item_dir.name}: missing goal.md")
                continue
            try:
                post = frontmatter.load(goal_path)
                meta = post.metadata
                if meta.get("status") != "published":
                    counts.skipped += 1
                    continue
                slug = item_dir.name
                external_refs = goal_map.get(slug) or {}
                content_id = uuid.UUID(str(meta["id"]))
                tree = _tree_hash(self.content_root, f"goals/{slug}")
                existing = GoalDefinition.objects.filter(content_id=content_id).first()
                if existing and existing.content_hash == tree:
                    # The refs map is not part of the goal's tree hash: a map-only
                    # change still has to land.
                    if (existing.external_refs or {}) != external_refs:
                        GoalDefinition.objects.filter(pk=existing.pk).update(external_refs=external_refs)
                        existing.external_refs = external_refs
                        counts.updated += 1
                    else:
                        counts.skipped += 1
                    published_goals.append(existing)
                    continue
                fields = {
                    "slug": slug,
                    "name": str(meta.get("name") or slug),
                    "description": str(meta.get("description") or ""),
                    "status": "published",
                    "body": post.content.strip(),
                    "external_refs": external_refs,
                    "content_hash": tree,
                    "source_commit": commit,
                }
                if existing:
                    for k, v in fields.items():
                        setattr(existing, k, v)
                    existing.save()
                    counts.updated += 1
                    published_goals.append(existing)
                else:
                    created = GoalDefinition.objects.create(content_id=content_id, **fields)
                    counts.created += 1
                    published_goals.append(created)
            except Exception as exc:
                logger.exception("Failed loading goal %s", item_dir.name)
                counts.errors.append(f"goals/{item_dir.name}: {exc}")
        counts.warnings.extend(find_unrunnable_goals(published_goals))
        return counts

    def _load_personas(self, commit: str) -> LoadCounts:
        counts = LoadCounts()
        for item_dir in self._iter_item_dirs("personas"):
            persona_path = item_dir / "persona.md"
            if not persona_path.exists():
                counts.errors.append(f"personas/{item_dir.name}: missing persona.md")
                continue
            try:
                post = frontmatter.load(persona_path)
                meta = post.metadata
                if meta.get("status") != "published":
                    counts.skipped += 1
                    continue
                content_id = uuid.UUID(str(meta["id"]))
                tree = _tree_hash(self.content_root, f"personas/{item_dir.name}")
                body = post.content.strip()
                existing = Persona.objects.filter(content_id=content_id).first()
                if existing and existing.content_hash == tree:
                    counts.skipped += 1
                    continue
                if existing:
                    existing.user_persona = body
                    existing.slug = item_dir.name
                    existing.content_hash = tree
                    existing.source_commit = commit
                    existing.save(
                        update_fields=[
                            "user_persona",
                            "slug",
                            "content_hash",
                            "source_commit",
                            "updated_at",
                        ]
                    )
                    counts.updated += 1
                else:
                    Persona.objects.create(
                        user_persona=body,
                        content_id=content_id,
                        slug=item_dir.name,
                        content_hash=tree,
                        source_commit=commit,
                    )
                    counts.created += 1
            except Exception as exc:
                logger.exception("Failed loading persona %s", item_dir.name)
                counts.errors.append(f"personas/{item_dir.name}: {exc}")
        return counts
