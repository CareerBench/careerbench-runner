"""Shared API schemas."""
from __future__ import annotations

from ninja import Schema


class ConcurrencyErrorSchema(Schema):
    error: str
    active_tasks: int
    max_concurrent_tasks: int
    queue: str | None = None
