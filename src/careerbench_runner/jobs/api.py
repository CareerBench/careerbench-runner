"""Ninja API routes for synthetic data jobs."""
from __future__ import annotations

import uuid

from asgiref.sync import sync_to_async
from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from careerbench_runner.jobs.admission import ConcurrencyLimitReached
from careerbench_runner.core.schemas import ConcurrencyErrorSchema
from careerbench_runner.jobs.schemas import (
    JobAcceptedSchema,
    JobResumeAcceptedSchema,
    JobResumeSchema,
    JobRetrievalSchema,
    JobSubmissionSchema,
    PaginatedJobsSchema,
    TranscriptItemSchema,
)
from careerbench_runner.jobs.services import JobResumeService, JobRetrievalService, JobSubmissionService
from careerbench_runner.targets.services import TargetNotFound

router = Router(tags=["Synthetic Data"])


@router.post(
    "/generate-synthetic-data",
    response={202: JobAcceptedSchema, 429: ConcurrencyErrorSchema},
)
async def generate_synthetic_data(request: HttpRequest, payload: JobSubmissionSchema):
    """Starts paid work: every conversation is billed by the job's target and the persona model (and the judges with ``auto_evaluate``).

    Submit a batch job: one transcript per persona × goal × multiplier.
    Personas and goals must already be loaded (``just load-content``).
    Omit / null / empty ``persona_ids`` or ``goal_ids`` to use all loaded
    personas / published goals. Each transcript is one conversation with the
    job's target. Poll with ``GET /retrieve-synthetic-data``.

    ``judges``, ``eval_ids``, ``applicability_*`` and ``judge_mode`` are stored
    on the job and used by auto-eval (and by a later ``evaluate-job`` that
    omits them).

    Every learner turn calls the persona model, every advisor reply calls the
    target's model (except ``echo``), and ``auto_evaluate`` (on by default
    here) calls the judges when the job finishes. The Explorer's New job page
    shows which models and accounts a job will bill before it starts.
    """
    try:
        result = await sync_to_async(JobSubmissionService().submit)(payload)
        return 202, result
    except ConcurrencyLimitReached as e:
        return 429, ConcurrencyErrorSchema(
            error=f"Queue {e.queue} is at its concurrency cap. Try again later.",
            active_tasks=e.active_tasks,
            max_concurrent_tasks=e.max_concurrent_tasks,
            queue=e.queue,
        )
    except TargetNotFound as e:
        raise HttpError(404, str(e)) from e
    except ValueError as e:
        raise HttpError(400, str(e)) from e


@router.post(
    "/resume-synthetic-job",
    response={202: JobResumeAcceptedSchema, 429: ConcurrencyErrorSchema},
)
async def resume_synthetic_job(request: HttpRequest, payload: JobResumeSchema):
    """Starts paid work: every conversation it re-runs is billed by the job's target and the persona model (and the judges with ``auto_evaluate``).

    Reset and re-dispatch pending / stuck / failed transcripts on a job.
    Completed transcripts are left untouched. Incomplete ones are wiped
    (messages, session_ref, metrics) and run again from scratch in a new session.
    """
    try:
        result = await sync_to_async(JobResumeService().resume)(payload.synthetic_job_id)
        return 202, result
    except ConcurrencyLimitReached as e:
        return 429, ConcurrencyErrorSchema(
            error=f"Queue {e.queue} is at its concurrency cap. Try again later.",
            active_tasks=e.active_tasks,
            max_concurrent_tasks=e.max_concurrent_tasks,
            queue=e.queue,
        )
    except ValueError as e:
        # Distinguish not found vs nothing to resume
        msg = str(e)
        if msg.startswith("Job not found"):
            raise HttpError(404, msg) from e
        raise HttpError(400, msg) from e


@router.get("/retrieve-synthetic-data", response=JobRetrievalSchema)
async def retrieve_synthetic_data(
    request: HttpRequest,
    synthetic_job_id: uuid.UUID,
    page: int = 1,
    page_size: int = 50,
    include_messages: bool = False,
):
    """Poll job status and retrieve paginated transcript results."""
    try:
        return await sync_to_async(JobRetrievalService().retrieve)(
            job_uuid=synthetic_job_id,
            page=page,
            page_size=page_size,
            include_messages=include_messages,
        )
    except ValueError as e:
        raise HttpError(404, str(e)) from e


@router.get("/synthetic-jobs", response=PaginatedJobsSchema)
async def list_synthetic_jobs(
    request: HttpRequest,
    target_id: uuid.UUID | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 50,
):
    """List jobs, newest first, with per-status transcript totals."""
    return await sync_to_async(JobRetrievalService().list_jobs)(
        target_id=target_id, status=status, page=page, page_size=page_size
    )


@router.get("/transcripts/{transcript_uuid}", response=TranscriptItemSchema)
async def get_transcript(
    request: HttpRequest,
    transcript_uuid: uuid.UUID,
    include_messages: bool = True,
    include_events: bool = False,
):
    """One transcript with its messages (and, for MCP targets, tool-call events)."""
    try:
        return await sync_to_async(JobRetrievalService().transcript_detail)(
            transcript_uuid, include_messages=include_messages, include_events=include_events
        )
    except ValueError as e:
        raise HttpError(404, str(e)) from e
