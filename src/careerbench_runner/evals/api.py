"""Ninja API routes for evaluation runs."""
from __future__ import annotations

import uuid

from asgiref.sync import sync_to_async
from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from careerbench_runner.jobs.admission import ConcurrencyLimitReached
from careerbench_runner.core.schemas import ConcurrencyErrorSchema
from careerbench_runner.evals.schemas import (
    EvalRunAcceptedSchema,
    EvalRunCancelSchema,
    EvalRunRetrievalSchema,
    EvalRunSubmissionSchema,
    PaginatedEvalRunsSchema,
)
from careerbench_runner.evals.services import (
    EvalRunCancelService,
    EvalRunNotCancelable,
    EvalRunRetrievalService,
    EvalRunSubmissionService,
)

router = Router(tags=["Evaluations"])


@router.post(
    "/evaluate-job",
    response={202: EvalRunAcceptedSchema, 429: ConcurrencyErrorSchema},
)
async def evaluate_job(request: HttpRequest, payload: EvalRunSubmissionSchema):
    """Score chats on a synthetic job with a multi-provider judge panel.

    Pass ``eval_ids`` to run a subset (content-repo ids from ``GET /api/evals``).
    Omit / null / empty ``eval_ids`` to run all published evals. ``judge_mode``
    picks synchronous calls (default) or the providers' Batch API; the run
    reports its batches in ``GET /retrieve-eval-run``.
    """
    try:
        result = await sync_to_async(EvalRunSubmissionService().submit)(payload)
        return 202, result
    except ConcurrencyLimitReached as e:
        return 429, ConcurrencyErrorSchema(
            error=f"Queue {e.queue} is at its concurrency cap. Try again later.",
            active_tasks=e.active_tasks,
            max_concurrent_tasks=e.max_concurrent_tasks,
            queue=e.queue,
        )
    except ValueError as e:
        raise HttpError(400, str(e)) from e


@router.get("/retrieve-eval-run", response=EvalRunRetrievalSchema)
async def retrieve_eval_run(
    request: HttpRequest,
    eval_run_id: uuid.UUID,
    page: int = 1,
    page_size: int = 50,
):
    """Poll eval-run status and paginated per-judge results."""
    try:
        return await sync_to_async(EvalRunRetrievalService().retrieve)(
            run_uuid=eval_run_id,
            page=page,
            page_size=page_size,
        )
    except ValueError as e:
        raise HttpError(404, str(e)) from e


@router.get("/eval-runs", response=PaginatedEvalRunsSchema)
async def list_eval_runs(
    request: HttpRequest,
    synthetic_job_id: uuid.UUID | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 50,
):
    """List eval runs, newest first, with pass/fail/N-A totals."""
    return await sync_to_async(EvalRunRetrievalService().list_runs)(
        synthetic_job_id=synthetic_job_id, status=status, page=page, page_size=page_size
    )


@router.post("/eval-runs/{eval_run_id}/cancel", response={202: EvalRunCancelSchema})
async def cancel_eval_run(request: HttpRequest, eval_run_id: uuid.UUID):
    """Stop a running eval run: open provider batches are canceled, pending pairs are failed as
    ``Canceled``, and the run settles (partial or failed). 409 once the run is terminal."""
    try:
        return 202, await sync_to_async(EvalRunCancelService().cancel)(eval_run_id)
    except EvalRunNotCancelable as e:
        raise HttpError(409, str(e)) from e
    except ValueError as e:
        raise HttpError(404, str(e)) from e
