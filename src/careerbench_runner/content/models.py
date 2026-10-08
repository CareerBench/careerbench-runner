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


class Persona(UUIDModel, TimestampedModel):
    """Behavioral script for synthetic conversations (not an account on the advisor's side)."""

    user_persona = models.TextField(
        help_text="Full persona description: summary, personal context, and behavior.",
    )
    geography = models.CharField(max_length=128, blank=True, default="")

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


class GoalDefinition(UUIDModel, TimestampedModel):
    """Published goal fixture from goals/<slug>/goal.md."""

    content_id = models.UUIDField(unique=True, db_index=True)
    slug = models.CharField(max_length=255, db_index=True)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    status = models.CharField(max_length=32, default="published")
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
    """Published eval fixture from evals/<slug>/."""

    content_id = models.UUIDField(unique=True, db_index=True)
    slug = models.CharField(max_length=255, db_index=True)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    status = models.CharField(max_length=32, default="published")
    judge_body = models.TextField()
    applicability_body = models.TextField(blank=True, default="")
    content_hash = models.CharField(max_length=64)
    source_commit = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        ordering = ["slug"]

    def __str__(self) -> str:
        return self.slug
