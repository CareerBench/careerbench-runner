"""Bench content: personas, goals and eval definitions loaded from eval-persona-goal-content.

The fixed instrument of every iteration; read-only at runtime, refreshed by
``manage.py load_content``.
"""
from __future__ import annotations

from django.db import models

from careerbench_runner.core.models import TimestampedModel, UUIDModel


class PersonaQuerySet(models.QuerySet):
    """Custom queries for Persona."""

    def filter_geography(self, geography: str) -> PersonaQuerySet:
        return self.filter(geography=geography)

    def random_subset(self, count: int) -> PersonaQuerySet:
        return self.order_by("?")[:count]


class PersonaManager(models.Manager.from_queryset(PersonaQuerySet)):
    """Manager exposing PersonaQuerySet methods."""


# The Explorer demo fixture (explorer/fixtures/explorer_demo.json) names its personas, goals and
# evals demo_*, so they never collide with real bench content.
DEMO_SLUG_PREFIX = "demo_"


def without_demo(queryset: models.QuerySet) -> models.QuerySet:
    """Drop the demo fixture's items once real bench content is loaded, so the two don't mix."""
    real = queryset.exclude(slug__startswith=DEMO_SLUG_PREFIX)
    if real.exclude(slug="").exists():
        return real
    return queryset


class ContentStatus(models.TextChoices):
    PUBLISHED = "published", "Published"
    PROPOSED = "proposed", "Proposed"
    # No longer in the content repo. The row stays because transcripts and eval results point at it.
    REMOVED = "removed", "Removed"


class Persona(UUIDModel, TimestampedModel):
    """Behavioral script for synthetic conversations (not an account on the advisor's side)."""

    user_persona = models.TextField(
        help_text="Full persona description: summary, personal context, and behavior.",
    )
    geography = models.CharField(max_length=128, blank=True, default="")
    name = models.CharField(max_length=255, blank=True, default="")
    description = models.TextField(blank=True, default="")
    status = models.CharField(max_length=32, choices=ContentStatus.choices, default=ContentStatus.PUBLISHED)
    labels = models.JSONField(default=dict, blank=True, help_text="From personas/persona_labels.yml.")
    persona_config = models.JSONField(null=True, blank=True)
    validation_stats = models.JSONField(null=True, blank=True)

    # Content-repo provenance (eval-persona-goal-content)
    content_id = models.UUIDField(null=True, blank=True, unique=True, db_index=True)
    slug = models.CharField(max_length=255, blank=True, default="")
    content_hash = models.CharField(max_length=64, blank=True, default="")
    source_commit = models.CharField(max_length=64, blank=True, default="")

    objects = PersonaManager()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.slug or str(self.uuid)[:8]

    @property
    def display_name(self) -> str:
        return self.name or self.slug or str(self.uuid)[:8]


class GoalDefinition(UUIDModel, TimestampedModel):
    """Goal fixture from goals/<slug>/goal.md, published or proposed."""

    content_id = models.UUIDField(unique=True, db_index=True)
    slug = models.CharField(max_length=255, db_index=True)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    status = models.CharField(max_length=32, choices=ContentStatus.choices, default=ContentStatus.PUBLISHED)
    labels = models.JSONField(default=dict, blank=True, help_text="From goals/goal_labels.yml.")
    body = models.TextField()
    external_refs = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Advisor-side identifiers for this goal, from the goal refs map "
            "(each interface documents the key it reads). Empty: usable only by interfaces that need none."
        ),
    )
    content_hash = models.CharField(max_length=64)
    source_commit = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        ordering = ["slug"]

    def __str__(self) -> str:
        return self.slug


class EvalDefinition(UUIDModel, TimestampedModel):
    """Eval fixture from evals/<slug>/, published or proposed."""

    content_id = models.UUIDField(unique=True, db_index=True)
    slug = models.CharField(max_length=255, db_index=True)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    status = models.CharField(max_length=32, choices=ContentStatus.choices, default=ContentStatus.PUBLISHED)
    labels = models.JSONField(default=dict, blank=True, help_text="From evals/eval_labels.yml.")
    judge_config = models.JSONField(
        null=True,
        blank=True,
        help_text="The eval's own judge (single, majority_vote or panel) from judge.md frontmatter. Null: the deployment's JUDGE_PANEL.",
    )
    validation_stats = models.JSONField(null=True, blank=True, help_text="Agreement with expert labels, from judge.md frontmatter.")
    research_grounding = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "A source id from evals/_schemas/content/research_sources.yml. When set, confidence is "
            "not_applicable and the Explorer shows that source's studies."
        ),
    )
    judge_body = models.TextField()
    applicability_body = models.TextField(blank=True, default="")
    applicability_judge_config = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "The applicability gate's own judge (single, majority_vote or panel) from applicability.md "
            "frontmatter. Null: the run's applicability model."
        ),
    )
    dag = models.JSONField(
        null=True,
        blank=True,
        help_text="An eval declared as steps (eval.yml): the steps with every file they name inlined, and the verdict. Null for a judge.md eval.",
    )
    content_hash = models.CharField(max_length=64)
    source_commit = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        ordering = ["slug"]

    def __str__(self) -> str:
        return self.slug


class CandidateKind(models.TextChoices):
    EVAL = "evals", "Eval"
    PERSONA = "personas", "Persona"
    GOAL = "goals", "Goal"


class Candidate(UUIDModel, TimestampedModel):
    """An item from candidates/<kind>/<slug>/ in the content repo: not human graded or validated.

    Kept apart from the bench tables so job, evaluation and run code can never pick one up.
    Nothing references a candidate, so the loader deletes rows whose folder is gone.
    """

    kind = models.CharField(max_length=16, choices=CandidateKind.choices)
    content_id = models.UUIDField()
    slug = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    body = models.TextField()
    labels = models.JSONField(default=dict, blank=True, help_text="From candidates/<kind>/<kind>_labels.yml.")
    content_hash = models.CharField(max_length=64)
    source_commit = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["kind", "content_id"], name="candidate_unique_kind_content_id"),
            models.UniqueConstraint(fields=["kind", "slug"], name="candidate_unique_kind_slug"),
        ]

    def __str__(self) -> str:
        return f"{self.kind}/{self.slug}"


class ContentSnapshot(models.Model):
    """One row per content load: which commit is loaded and the label vocabularies it ships.

    Only the latest row is read. ``vocabularies`` maps ``personas``, ``goals`` and ``evals`` to the
    ``dimensions`` block of that kind's ``_schemas/content/labels.yml`` (empty when the file is missing),
    ``tool_servers`` to the ``servers`` of ``evals/_schemas/content/tool_servers.yml``, and
    ``research_sources`` to the ``sources`` of ``evals/_schemas/content/research_sources.yml``: kept
    here because a deployment has no content checkout to read them from after the load.
    """

    commit = models.CharField(max_length=64)
    branch = models.CharField(max_length=255, blank=True, default="")
    vocabularies = models.JSONField(default=dict, blank=True)
    loaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-loaded_at", "-id"]
        get_latest_by = "loaded_at"

    def __str__(self) -> str:
        return self.version_label

    @property
    def version_label(self) -> str:
        short = self.commit[:7]
        if self.branch and self.branch != "HEAD":
            return f"{self.branch} @ {short}"
        return short
