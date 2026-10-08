"""API schemas for bench content."""
from __future__ import annotations

import uuid
from typing import Any

from ninja import Schema


class GoalOutputSchema(Schema):
    """Published goal from eval-persona-goal-content."""

    goal_id: uuid.UUID  # content_id
    slug: str
    name: str
    description: str | None = None
    external_refs: dict[str, Any] = {}
    content_hash: str | None = None


class PersonaOutputSchema(Schema):
    persona_uuid: uuid.UUID
    user_persona: str
    geography: str | None = None
    slug: str | None = None
    content_id: uuid.UUID | None = None


class EvalListItemSchema(Schema):
    """Published eval fixture summary."""

    eval_id: uuid.UUID  # content_id from eval-persona-goal-content
    slug: str
    name: str
    description: str | None = None
    content_hash: str | None = None
