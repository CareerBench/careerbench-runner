"""Synthetic job business logic."""
from __future__ import annotations

import logging
import random
import uuid

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from careerbench_runner.jobs import queues
from careerbench_runner.jobs.admission import AdmissionGate
from careerbench_runner.jobs.enums import JobStatus, TranscriptStatus
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.registry import registry
from careerbench_runner.llm.config import (
    check_persona_llm,
    persona_snapshot_from_override,
    persona_snapshot_from_settings,
)
from careerbench_runner.jobs.models import Message, SyntheticJob, Transcript, TranscriptMetadata
from careerbench_runner.jobs.signals import job_terminal
from careerbench_runner.jobs.schemas import (
    JobAcceptedSchema,
    JobListItemSchema,
    JobMetricsSchema,
    JobResumeAcceptedSchema,
    PaginatedJobsSchema,
    JobRetrievalSchema,
    JobSubmissionSchema,
    JobTotalsSchema,
    MessageItemSchema,
    PaginatedTranscriptsSchema,
    TranscriptEventSchema,
    TranscriptItemSchema,
    TranscriptMetricsSchema,
)
from careerbench_runner.content.models import ContentStatus, Persona
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.services import TargetService, target_to_ref

logger = logging.getLogger(__name__)


def resolve_persona(persona_id: uuid.UUID) -> Persona:
    """Resolve by service uuid or content_id."""
    persona = Persona.objects.filter(uuid=persona_id).first()
    if persona:
        return persona
    persona = Persona.objects.filter(content_id=persona_id).first()
    if persona:
        return persona
    raise ValueError(f"Persona not found: {persona_id}")


def choose_pairs(
    personas: list[Persona], goals: list, submission: JobSubmissionSchema
) -> tuple[list[tuple[Persona, object]], dict | None]:
    """Every persona × goal pair, or a seeded random sample of them; plus the job's generation_spec.

    The same pools (in the same order), sample size and seed always pick the same pairs.
    """
    pairs = []
    for persona in personas:
        for goal in goals:
            pairs.append((persona, goal))

    spec: dict = {}
    if submission.max_turns:
        spec["max_turns"] = submission.max_turns
    if submission.sample_size:
        if submission.sample_size > len(pairs):
            raise ValueError(
                f"sample_size {submission.sample_size} is larger than the {len(pairs)} persona × goal pairs"
            )
        seed = submission.seed
        if seed is None:
            seed = random.SystemRandom().randrange(1, 1_000_000)
        pairs = random.Random(seed).sample(pairs, submission.sample_size)
        spec["sample_size"] = submission.sample_size
        spec["seed"] = seed
        spec["pairs_available"] = len(personas) * len(goals)
    return pairs, spec or None


def waits_for_target(target: Target) -> bool:
    """A dataset's own target that is still starting: its job is built now and dispatched by mark_ready."""
    return target.job_scoped and target.status == TargetStatus.PROVISIONING


class JobBuilder:
    """Creates SyntheticJob and Transcript rows from a submission payload."""

    def build(
        self, submission: JobSubmissionSchema, target: Target | None = None
    ) -> tuple[SyntheticJob, list[Transcript]]:
        from careerbench_runner.content.models import GoalDefinition

        if submission.persona_ids:
            personas = [resolve_persona(pid) for pid in submission.persona_ids]
        else:
            personas = list(Persona.objects.filter(status=ContentStatus.PUBLISHED).order_by("slug"))
            if not personas:
                raise ValueError("No published personas loaded (persona_ids empty = all)")

        if submission.goal_ids:
            goals: list = []
            for gid in submission.goal_ids:
                try:
                    goals.append(GoalDefinition.objects.get(content_id=gid))
                except GoalDefinition.DoesNotExist as exc:
                    raise ValueError(f"Goal not found: {gid}") from exc
        else:
            goals = list(
                GoalDefinition.objects.filter(status="published").order_by("slug")
            )
            if not goals:
                raise ValueError("No published goals loaded (goal_ids empty = all)")

        target = target or TargetService().resolve(submission.target_id)
        if target.status != TargetStatus.READY and not waits_for_target(target):
            raise ValueError(
                f"Target {target.name} is not ready (status={target.status})"
            )
        interface = registry.get(target.interface)
        interface.validate_goals(goals)
        target_options = interface.validate_target_options(submission.target_options)
        multiplier = max(1, submission.multiplier)
        eval_spec = self._eval_spec(submission)
        persona_llm = (
            persona_snapshot_from_override(submission.persona_llm.model_dump())
            if submission.persona_llm
            else persona_snapshot_from_settings()
        )
        check_persona_llm(persona_llm)
        pairs, generation_spec = choose_pairs(personas, goals, submission)

        with transaction.atomic():
            job = SyntheticJob.objects.create(
                name=submission.job_name,
                target=target,
                target_options=target_options,
                auto_evaluate=submission.auto_evaluate,
                eval_spec=eval_spec,
                persona_llm=persona_llm,
                generation_spec=generation_spec,
            )
            transcripts: list[Transcript] = []
            for persona, goal in pairs:
                for _ in range(multiplier):
                    transcripts.append(
                        Transcript(
                            parent_job=job,
                            persona=persona,
                            goal=goal,
                            goal_tree=goal.content_hash or "",
                            persona_tree=persona.content_hash or "",
                        )
                    )
            Transcript.objects.bulk_create(transcripts)
            return job, transcripts

    @staticmethod
    def _eval_spec(submission: JobSubmissionSchema) -> dict | None:
        from careerbench_runner.content.models import EvalDefinition
        from careerbench_runner.evals.services import eval_spec_from_submission

        if submission.eval_ids:
            found = set(
                EvalDefinition.objects.filter(
                    status="published", content_id__in=submission.eval_ids
                ).values_list("content_id", flat=True)
            )
            missing = [u for u in submission.eval_ids if u not in found]
            if missing:
                raise ValueError(
                    "Unknown or unpublished eval_ids: "
                    + ", ".join(sorted(str(u) for u in missing))
                )
        return eval_spec_from_submission(submission)


class JobDispatcher:
    """Enqueues Celery tasks for transcript sub-jobs on the target's queue."""

    def dispatch(self, transcripts: list[Transcript]) -> None:
        from careerbench_runner.jobs.tasks import run_transcript

        if not transcripts:
            return
        # All transcripts in a call belong to one job, so one lookup decides the queue.
        queue = queues.queue_for_interface(transcripts[0].parent_job.target.interface)
        for transcript in transcripts:
            run_transcript.apply_async(args=[str(transcript.uuid)], queue=queue)


class JobStatusReconciler:
    """Updates parent job status after a transcript completes."""

    def reconcile(self, transcript: Transcript) -> None:
        with transaction.atomic():
            job = SyntheticJob.objects.select_for_update().get(
                pk=transcript.parent_job_id
            )
            if job.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.PARTIAL):
                return
            statuses = list(job.transcripts.values_list("status", flat=True))
            if (
                TranscriptStatus.IN_PROGRESS in statuses
                or TranscriptStatus.PENDING in statuses
            ):
                if job.status == JobStatus.PENDING:
                    job.mark_in_progress()
                return
            if all(s == TranscriptStatus.COMPLETED for s in statuses):
                job.mark_completed()
            elif all(s == TranscriptStatus.FAILED for s in statuses):
                job.mark_failed()
            else:
                job.mark_partial()

        self._emit_terminal(job)

    @staticmethod
    def _emit_terminal(job: SyntheticJob) -> None:
        """Tell whoever listens (an extension's loop, for one) without ever breaking the reconciler."""
        for receiver, result in job_terminal.send_robust(sender=SyntheticJob, job=job):
            if isinstance(result, Exception):
                logger.error("job_terminal receiver %r failed for job %s", receiver, job.uuid, exc_info=result)


class JobRetrievalService:
    """Assembles poll/retrieve API responses."""

    def retrieve(
        self,
        job_uuid: uuid.UUID,
        page: int = 1,
        page_size: int = 50,
        include_messages: bool = False,
    ) -> JobRetrievalSchema:
        try:
            job = SyntheticJob.objects.get(uuid=job_uuid)
        except SyntheticJob.DoesNotExist as exc:
            raise ValueError(f"Job not found: {job_uuid}") from exc
        qs = job.transcripts.select_related("persona", "goal").order_by("created_at")
        total = qs.count()
        page = max(1, page)
        page_size = max(1, min(page_size, 200))
        start = (page - 1) * page_size
        page_items = list(qs[start : start + page_size])

        totals = self._compute_totals(job)
        metrics = (
            self._aggregate_metrics(job) if totals.transcripts_completed > 0 else None
        )

        items = [self._transcript_to_schema(t, include_messages) for t in page_items]
        return JobRetrievalSchema(
            synthetic_job_id=job.uuid,
            status=job.status,
            job_name=job.name,
            created_at=job.created_at,
            completed_at=job.completed_at,
            target=target_to_ref(job.target) if job.target_id else None,
            target_options=job.target_options or {},
            auto_evaluate=job.auto_evaluate,
            eval_spec=job.eval_spec,
            generation_spec=job.generation_spec,
            totals=totals,
            metrics=metrics,
            transcripts=PaginatedTranscriptsSchema(
                page=page,
                page_size=page_size,
                total=total,
                items=items,
            ),
        )

    def list_jobs(
        self,
        target_id: uuid.UUID | None = None,
        status: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> PaginatedJobsSchema:
        qs = SyntheticJob.objects.select_related("target").order_by("-created_at")
        if target_id is not None:
            qs = qs.filter(target__uuid=target_id)
        if status:
            qs = qs.filter(status=status)
        qs = qs.annotate(
            n_total=Count("transcripts"),
            n_pending=Count(
                "transcripts", filter=Q(transcripts__status=TranscriptStatus.PENDING)
            ),
            n_in_progress=Count(
                "transcripts",
                filter=Q(transcripts__status=TranscriptStatus.IN_PROGRESS),
            ),
            n_completed=Count(
                "transcripts", filter=Q(transcripts__status=TranscriptStatus.COMPLETED)
            ),
            n_failed=Count(
                "transcripts", filter=Q(transcripts__status=TranscriptStatus.FAILED)
            ),
        )
        total = qs.count()
        page = max(1, page)
        page_size = max(1, min(page_size, 200))
        start = (page - 1) * page_size
        items = [
            JobListItemSchema(
                synthetic_job_id=job.uuid,
                job_name=job.name,
                status=job.status,
                created_at=job.created_at,
                completed_at=job.completed_at,
                target=target_to_ref(job.target) if job.target_id else None,
                target_options=job.target_options or {},
                totals=JobTotalsSchema(
                    transcripts_total=job.n_total,
                    transcripts_pending=job.n_pending,
                    transcripts_in_progress=job.n_in_progress,
                    transcripts_completed=job.n_completed,
                    transcripts_failed=job.n_failed,
                ),
            )
            for job in qs[start : start + page_size]
        ]
        return PaginatedJobsSchema(page=page, page_size=page_size, total=total, items=items)

    def transcript_detail(
        self,
        transcript_uuid: uuid.UUID,
        include_messages: bool = True,
        include_events: bool = False,
    ) -> TranscriptItemSchema:
        try:
            transcript = Transcript.objects.select_related(
                "persona", "goal", "parent_job"
            ).get(uuid=transcript_uuid)
        except Transcript.DoesNotExist as exc:
            raise ValueError(f"Transcript not found: {transcript_uuid}") from exc
        item = self._transcript_to_schema(transcript, include_messages)
        if include_events:
            item.events = [
                TranscriptEventSchema(
                    sequence_number=e.sequence_number,
                    kind=e.kind,
                    name=e.name or None,
                    message_uuid=e.message_uuid,
                    is_error=e.is_error,
                    payload=e.payload or {},
                )
                for e in transcript.events.order_by("sequence_number")
            ]
        return item

    def _compute_totals(self, job: SyntheticJob) -> JobTotalsSchema:
        counts = job.transcripts.values("status").annotate(c=Count("id"))
        by_status = {row["status"]: row["c"] for row in counts}
        return JobTotalsSchema(
            transcripts_total=job.transcripts.count(),
            transcripts_pending=by_status.get(TranscriptStatus.PENDING, 0),
            transcripts_in_progress=by_status.get(TranscriptStatus.IN_PROGRESS, 0),
            transcripts_completed=by_status.get(TranscriptStatus.COMPLETED, 0),
            transcripts_failed=by_status.get(TranscriptStatus.FAILED, 0),
        )

    def _aggregate_metrics(self, job: SyntheticJob) -> JobMetricsSchema:
        agg = job.transcripts.filter(status=TranscriptStatus.COMPLETED).aggregate(
            messages=Sum("message_count"),
            prompt=Sum("prompt_tokens"),
            completion=Sum("completion_tokens"),
        )
        ttft_vals = [
            t.avg_ttft_ms
            for t in job.transcripts.filter(
                status=TranscriptStatus.COMPLETED, avg_ttft_ms__isnull=False
            )
        ]
        avg_ttft = sum(ttft_vals) / len(ttft_vals) if ttft_vals else None
        return JobMetricsSchema(
            message_count=agg["messages"] or 0,
            avg_ttft_ms=avg_ttft,
            prompt_tokens=agg["prompt"] or 0,
            completion_tokens=agg["completion"] or 0,
        )

    def _transcript_to_schema(
        self, transcript: Transcript, include_messages: bool
    ) -> TranscriptItemSchema:
        metrics = None
        if transcript.status == TranscriptStatus.COMPLETED:
            metrics = TranscriptMetricsSchema(
                message_count=transcript.message_count,
                avg_ttft_ms=transcript.avg_ttft_ms,
                prompt_tokens=transcript.prompt_tokens,
                completion_tokens=transcript.completion_tokens,
            )
        messages = None
        if include_messages:
            messages = [
                MessageItemSchema(
                    uuid=m.uuid,
                    type=m.type,
                    text_content=m.text_content,
                    sequence_number=m.sequence_number,
                    created_at=m.created_at,
                )
                for m in transcript.messages.order_by("sequence_number")
            ]
        return TranscriptItemSchema(
            transcript_uuid=transcript.uuid,
            synthetic_job_id=transcript.parent_job.uuid,
            persona_uuid=transcript.persona.uuid,
            goal_id=transcript.goal.content_id if transcript.goal_id else None,
            session_ref=transcript.session_ref or {},
            status=transcript.status,
            completion_reason=transcript.completion_reason or None,
            metrics=metrics,
            messages=messages,
        )


class JobSubmissionService:
    """Orchestrates job acceptance: gate, build, dispatch."""

    def __init__(
        self,
        gate: AdmissionGate | None = None,
        builder: JobBuilder | None = None,
        dispatcher: JobDispatcher | None = None,
    ) -> None:
        self.gate = gate or AdmissionGate()
        self.builder = builder or JobBuilder()
        self.dispatcher = dispatcher or JobDispatcher()

    def submit(self, submission: JobSubmissionSchema) -> JobAcceptedSchema:
        target = TargetService().resolve(submission.target_id)
        self.gate.check(queues.queue_for_interface(target.interface))
        job, transcripts = self.builder.build(submission, target=target)
        self.dispatcher.dispatch(transcripts)
        return self.accepted(job, transcripts)

    def submit_on_new_target(self, submission: JobSubmissionSchema, interface_key: str) -> JobAcceptedSchema:
        """Start a target for this dataset alone; the conversations wait for it to come up."""
        interface = registry.get(interface_key)
        self.gate.check(queues.queue_for_interface(interface.key))
        with transaction.atomic():
            target = TargetService().create_for_job(interface, submission.job_name)
            submission = submission.model_copy(update={"target_id": target.uuid})
            job, transcripts = self.builder.build(submission, target=target)
        if not waits_for_target(target):
            self.dispatcher.dispatch(transcripts)
        return self.accepted(job, transcripts)

    @staticmethod
    def accepted(job: SyntheticJob, transcripts: list[Transcript]) -> JobAcceptedSchema:
        return JobAcceptedSchema(
            synthetic_job_id=job.uuid,
            status=job.status,
            created_at=job.created_at,
            transcripts_total=len(transcripts),
            target=target_to_ref(job.target),
            target_options=job.target_options or {},
            auto_evaluate=job.auto_evaluate,
            eval_spec=job.eval_spec,
            generation_spec=job.generation_spec,
        )


class JobResumeService:
    """Reset incomplete transcripts and re-dispatch them."""

    def __init__(
        self,
        gate: AdmissionGate | None = None,
        dispatcher: JobDispatcher | None = None,
    ) -> None:
        self.gate = gate or AdmissionGate()
        self.dispatcher = dispatcher or JobDispatcher()

    def resume(self, job_uuid: uuid.UUID) -> JobResumeAcceptedSchema:
        try:
            job = SyntheticJob.objects.get(uuid=job_uuid)
        except SyntheticJob.DoesNotExist as exc:
            raise ValueError(f"Job not found: {job_uuid}") from exc

        incomplete = list(
            job.transcripts.incomplete().select_related("persona", "goal")
        )
        if not incomplete:
            raise ValueError(
                "Nothing to resume: no pending, in_progress, or failed transcripts"
            )

        if job.status not in (JobStatus.PENDING, JobStatus.IN_PROGRESS):
            self.gate.check(queues.queue_for_interface(job.target.interface))

        with transaction.atomic():
            # A dataset's own target is torn down when the dataset settles; resuming starts its replacement.
            if job.target.job_scoped and job.target.status in (TargetStatus.FAILED, TargetStatus.TORN_DOWN):
                interface = registry.get(job.target.interface)
                job.target = TargetService().create_for_job(interface, job.name, previous=job.target)
            for transcript in incomplete:
                self._reset_transcript(transcript)
            job.status = JobStatus.PENDING if waits_for_target(job.target) else JobStatus.IN_PROGRESS
            job.completed_at = None
            job.save(update_fields=["target", "status", "completed_at", "updated_at"])

        to_dispatch = list(job.transcripts.incomplete())
        if not waits_for_target(job.target):
            self.dispatcher.dispatch(to_dispatch)
        return JobResumeAcceptedSchema(
            synthetic_job_id=job.uuid,
            status=job.status,
            transcripts_reset=len(to_dispatch),
            transcripts_total=job.transcripts.count(),
        )

    @staticmethod
    def _reset_transcript(transcript: Transcript) -> None:
        Message.objects.filter(transcript=transcript).delete()
        TranscriptMetadata.objects.filter(transcript=transcript).delete()
        transcript.status = TranscriptStatus.PENDING
        transcript.completion_reason = ""
        transcript.completed_at = None
        transcript.celery_task_id = ""
        transcript.session_ref = {}
        transcript.message_count = 0
        transcript.prompt_tokens = 0
        transcript.completion_tokens = 0
        transcript.cached_tokens = 0
        transcript.total_cost = 0.0
        transcript.avg_ttft_ms = None
        transcript.save()
