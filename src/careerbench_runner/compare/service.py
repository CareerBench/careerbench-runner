"""Run-vs-baseline comparison as JSON.

Thin serializer over ``explorer.queries.build_comparison`` so the API and the
Explorer UI compute identical numbers. The only addition is the applicability
drift flag: a pass-rate delta is not comparable when the number of applicable
rows moved materially between runs (the "induced-category effect").
"""
from __future__ import annotations

import uuid

from django.conf import settings

from careerbench_runner.compare.schemas import (
    CompareCellSchema,
    CompareColumnSchema,
    CompareDetCellSchema,
    CompareDetRowSchema,
    CompareRowSchema,
    CompareSchema,
)
from careerbench_runner.explorer import queries
from careerbench_runner.jobs.models import EvalRun
from careerbench_runner.targets.services import target_to_ref

SORTS = ("divergent", "pass_asc", "pass_desc", "name")


class EvalRunNotFound(LookupError):
    """One or more requested eval runs do not exist."""


def parse_uuid_csv(raw: str | None, name: str) -> list[uuid.UUID]:
    values: list[uuid.UUID] = []
    for token in (raw or "").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            value = uuid.UUID(token)
        except ValueError as exc:
            raise ValueError(f"{name}: not a uuid: {token}") from exc
        if value not in values:
            values.append(value)
    return values


def _drifted(candidate: int | None, baseline: int | None, threshold: float) -> bool:
    if candidate is None or baseline is None:
        return False
    return abs(candidate - baseline) / max(baseline, 1) > threshold


def compare_eval_runs(
    eval_run_ids: list[uuid.UUID],
    baseline_id: uuid.UUID | None = None,
    goal_ids: list[uuid.UUID] | None = None,
    sort: str = "divergent",
    include_deterministic: bool = False,
) -> CompareSchema:
    if not 2 <= len(eval_run_ids) <= 3:
        raise ValueError("eval_run_ids must list 2 to 3 distinct eval runs")
    if sort not in SORTS:
        raise ValueError(f"sort must be one of {', '.join(SORTS)}")
    baseline_id = baseline_id or eval_run_ids[0]
    if baseline_id not in eval_run_ids:
        raise ValueError("baseline must be one of eval_run_ids")

    runs_by_uuid = {
        run.uuid: run
        for run in EvalRun.objects.select_related(
            "synthetic_job", "synthetic_job__target"
        ).filter(uuid__in=eval_run_ids)
    }
    missing = [str(rid) for rid in eval_run_ids if rid not in runs_by_uuid]
    if missing:
        raise EvalRunNotFound("Unknown eval_run_id: " + ", ".join(missing))
    runs = [runs_by_uuid[rid] for rid in eval_run_ids]

    comparison = queries.build_comparison(
        runs,
        baseline_id,
        tab="deterministic" if include_deterministic else "llm",
        sort=sort,
        goals=goal_ids,
    )
    threshold = settings.COMPARE_APPLICABILITY_DRIFT_THRESHOLD

    rows: list[CompareRowSchema] = []
    judged_by_run: dict[uuid.UUID, int] = {run.uuid: 0 for run in runs}
    for row in comparison.rows:
        baseline_cell = row.cells[0]
        cells: list[CompareCellSchema] = []
        for cell in row.cells:
            drift = (
                False
                if cell.is_baseline
                else _drifted(cell.judged, baseline_cell.judged, threshold)
            )
            judged_by_run[cell.run_uuid] += cell.judged or 0
            cells.append(
                CompareCellSchema(
                    eval_run_id=cell.run_uuid,
                    is_baseline=cell.is_baseline,
                    present=cell.present,
                    pass_pct=cell.pass_pct,
                    delta_pp=cell.delta,
                    judged=cell.judged,
                    not_applicable=cell.not_applicable,
                    applicability_drift=drift,
                )
            )
        rows.append(
            CompareRowSchema(
                eval_id=row.content_id,
                slug=row.slug,
                name=row.name,
                spread=row.spread,
                applicability_drift=any(c.applicability_drift for c in cells),
                cells=cells,
            )
        )

    columns: list[CompareColumnSchema] = []
    for col in comparison.columns:
        run = runs_by_uuid[col.run_uuid]
        duration = None
        if run.completed_at is not None:
            duration = (run.completed_at - run.created_at).total_seconds()
        columns.append(
            CompareColumnSchema(
                eval_run_id=col.run_uuid,
                name=col.name,
                is_baseline=col.is_baseline,
                advisor_label=col.advisor_label,
                target=(
                    target_to_ref(run.synthetic_job.target)
                    if run.synthetic_job.target_id
                    else None
                ),
                pass_pct=col.pass_pct,
                delta_pp=col.delta,
                better=col.better,
                worse=col.worse,
                flat=col.flat,
                judged=judged_by_run[col.run_uuid],
                duration_seconds=duration,
            )
        )

    deterministic = [
        CompareDetRowSchema(
            key=det.key,
            name=det.name,
            kind=det.kind,
            description=det.description,
            spread=det.spread,
            cells=[
                CompareDetCellSchema(
                    eval_run_id=c.run_uuid,
                    is_baseline=c.is_baseline,
                    available=c.available,
                    display=c.display,
                    pct=c.pct,
                    delta_pp=c.delta,
                )
                for c in det.cells
            ],
        )
        for det in comparison.det_rows
    ]

    return CompareSchema(
        baseline_eval_run_id=comparison.baseline_uuid,
        sort=comparison.sort,
        goal_ids=comparison.goals,
        applicability_drift_threshold=threshold,
        columns=columns,
        rows=rows,
        deterministic=deterministic,
    )
