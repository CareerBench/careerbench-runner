"""Ninja API route for comparing eval runs."""
from __future__ import annotations

from asgiref.sync import sync_to_async
from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from careerbench_runner.compare.schemas import CompareSchema
from careerbench_runner.compare.service import EvalRunNotFound, compare_eval_runs, parse_uuid_csv

router = Router(tags=["Compare"])


@router.get("/compare", response=CompareSchema)
async def compare(
    request: HttpRequest,
    eval_run_ids: str,
    baseline: str | None = None,
    goal_ids: str | None = None,
    sort: str = "divergent",
    include_deterministic: bool = False,
):
    """Per-eval pass rates and deltas for 2 to 3 eval runs against a baseline.

    ``eval_run_ids`` and ``goal_ids`` are comma-separated uuids. ``baseline``
    defaults to the first eval run. Rows carry ``judged`` (the n behind each
    pass_pct) and ``applicability_drift`` when that n moved by more than
    ``COMPARE_APPLICABILITY_DRIFT_THRESHOLD`` vs the baseline.
    """
    try:
        run_ids = parse_uuid_csv(eval_run_ids, "eval_run_ids")
        baseline_id = parse_uuid_csv(baseline, "baseline")
        if len(baseline_id) > 1:
            raise ValueError("baseline must be a single uuid")
        goals = parse_uuid_csv(goal_ids, "goal_ids")
        return await sync_to_async(compare_eval_runs)(
            run_ids,
            baseline_id=baseline_id[0] if baseline_id else None,
            goal_ids=goals or None,
            sort=sort,
            include_deterministic=include_deterministic,
        )
    except EvalRunNotFound as e:
        raise HttpError(404, str(e)) from e
    except ValueError as e:
        raise HttpError(400, str(e)) from e
