"""Pydantic schemas for advisor targets."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from ninja import Field, Schema


class TargetCreateSchema(Schema):
    """Register a target.

    A static target is an endpoint you run yourself: ``name``, ``interface`` and
    ``url``, ready at once. An interface that starts its own runtimes reads
    ``options`` (its own shape; ``GET /api/targets/interfaces`` describes each)
    and answers ``provisioning`` until the runtime is up.
    """

    name: str = Field(..., min_length=1, max_length=255)
    interface: str = Field(..., description="A registered target interface (GET /api/targets/interfaces)")
    url: str | None = Field(None, max_length=500, description="Static targets: the advisor's endpoint")
    options: dict[str, Any] = Field(
        default_factory=dict,
        description="Interface-specific creation options; empty for a static target",
    )


class TargetInterfaceSchema(Schema):
    """A target interface this deployment can run (a registered interface app)."""

    key: str
    label: str
    description: str = Field("", description="What the interface talks to and what its options are")
    queue: str
    is_default: bool


class TargetRefSchema(Schema):
    """Compact target reference embedded in job payloads."""

    target_id: uuid.UUID
    name: str
    interface: str
    url: str


class TargetOutputSchema(Schema):
    target_id: uuid.UUID
    name: str
    interface: str
    url: str
    status: str
    job_scoped: bool = Field(False, description="Started for one dataset and torn down when it ends")
    details: dict[str, Any] | None = Field(
        None, description="What the interface knows about this target beyond the row (a provisioned runtime, say); null otherwise"
    )
    created_at: datetime


class TargetTeardownSchema(Schema):
    target_id: uuid.UUID
    status: str
