"""Pydantic schemas for GET /api/compare."""
from __future__ import annotations

import uuid

from ninja import Schema

from careerbench_runner.targets.schemas import TargetRefSchema


class CompareCellSchema(Schema):
    eval_run_id: uuid.UUID
    is_baseline: bool
    present: bool
    pass_pct: int | None = None
    delta_pp: int | None = None  # vs baseline; None on the baseline column
    judged: int | None = None  # applicable rows with a verdict (n for pass_pct)
    not_applicable: int | None = None
    applicability_drift: bool = False


class CompareRowSchema(Schema):
    eval_id: uuid.UUID | None = None
    slug: str
    name: str
    spread: int
    applicability_drift: bool
    cells: list[CompareCellSchema]  # baseline first, then eval_run_ids order


class CompareColumnSchema(Schema):
    eval_run_id: uuid.UUID
    name: str
    is_baseline: bool
    advisor_label: str
    target: TargetRefSchema | None = None
    pass_pct: int | None = None
    delta_pp: int | None = None
    better: int
    worse: int
    flat: int
    judged: int  # sum of judged rows across evals in scope
    duration_seconds: float | None = None


class CompareDetCellSchema(Schema):
    eval_run_id: uuid.UUID
    is_baseline: bool
    available: bool
    display: str
    pct: int | None = None
    delta_pp: int | None = None


class CompareDetRowSchema(Schema):
    key: str
    name: str
    kind: str
    description: str
    spread: int
    cells: list[CompareDetCellSchema]


class CompareSchema(Schema):
    baseline_eval_run_id: uuid.UUID
    sort: str
    goal_ids: list[uuid.UUID]
    applicability_drift_threshold: float
    columns: list[CompareColumnSchema]
    rows: list[CompareRowSchema]
    deterministic: list[CompareDetRowSchema]
