"""Eval run business logic."""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from asgiref.sync import async_to_sync
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from careerbench_runner.conf import check_panel_has_anthropic
from careerbench_runner.jobs import queues
from careerbench_runner.jobs.admission import AdmissionGate
from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, JudgeMode, TranscriptStatus
from careerbench_runner.evals.executor import (
    default_applicability_model,
    default_applicability_provider,
    row_effort,
    run_gate,
    run_judge,
)
from careerbench_runner.content.models import ContentStatus, EvalDefinition
from careerbench_runner.evals import tool_servers
from careerbench_runner.evals.judges import (
    JUDGE_SOURCE_CONFIGURED,
    JUDGE_SOURCE_OVERRIDE,
    eval_judge_slots,
    gate_slot,
    gate_slots_for,
    resolve_eval_gates,
    resolve_eval_judges,
    slots_for,
)
from careerbench_runner.jobs.models import EvalResult, EvalRun, JudgeBatch
from careerbench_runner.evals.reporting import BucketCounts, overall_buckets, pair_buckets
from careerbench_runner.evals.signals import eval_run_terminal
from careerbench_runner.evals.schemas import (
    EvalResultItemSchema,
    EvalRunAcceptedSchema,
    EvalRunCancelSchema,
    EvalRunRetrievalSchema,
    EvalRunSubmissionSchema,
    EvalRunListItemSchema,
    EvalRunTotalsSchema,
    JudgeBatchSchema,
    JudgeSpecSchema,
    PaginatedEvalResultsSchema,
    PaginatedEvalRunsSchema,
)
from careerbench_runner.evals.transcript import format_transcript
from careerbench_runner.jobs.models import SyntheticJob, Transcript

logger = logging.getLogger(__name__)


def normalize_judges(judges: list[JudgeSpecSchema] | None) -> list[dict[str, Any]]:
    """Resolve panel from payload or JUDGE_PANEL; enforce one model per provider."""
    if judges:
        raw = []
        for j in judges:
            item: dict[str, Any] = {
                "provider": j.provider,
                "model_identifier": j.model_identifier,
            }
            if j.effort:
                item["effort"] = j.effort
            raw.append(item)
    else:
        raw = list(settings.JUDGE_PANEL or [])
    if not raw:
        raise ValueError("Judge panel is empty")
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in raw:
        provider = str(item["provider"]).strip().lower()
        model = str(item["model_identifier"]).strip()
        if not provider or not model:
            raise ValueError("Each judge needs provider and model_identifier")
        if provider == "vertexai" and not settings.VERTEXAI_JUDGES_ENABLED:
            raise ValueError("vertexai judges are disabled (VERTEXAI_JUDGES_ENABLED)")
        if provider in seen:
            raise ValueError(f"Duplicate judge provider: {provider}")
        seen.add(provider)
        stored: dict[str, Any] = {"provider": provider, "model_identifier": model}
        effort = item.get("effort")
        if effort:
            stored["effort"] = str(effort).strip().lower()
        out.append(stored)
    check_panel_has_anthropic(list(seen))
    return out


def eval_spec_from_submission(submission) -> dict[str, Any] | None:
    """The subset of eval knobs a job submission actually set (None = not stored)."""
    spec: dict[str, Any] = {}
    if getattr(submission, "judges", None):
        spec["judges"] = normalize_judges(submission.judges)
    eval_ids = getattr(submission, "eval_ids", None)
    if eval_ids:
        spec["eval_ids"] = [str(u) for u in eval_ids]
    if getattr(submission, "applicability_model", None):
        spec["applicability_model"] = submission.applicability_model
    if getattr(submission, "applicability_provider", None):
        spec["applicability_provider"] = submission.applicability_provider
    if getattr(submission, "judge_mode", None):
        spec["judge_mode"] = submission.judge_mode
    return spec or None


def apply_job_eval_defaults(payload: EvalRunSubmissionSchema, job: SyntheticJob) -> EvalRunSubmissionSchema:
    """Fill omitted eval-run fields from the job's stored spec."""
    spec = job.eval_spec or {}
    data = payload.model_dump()
    if data.get("judges") is None and spec.get("judges"):
        data["judges"] = spec["judges"]
    if data.get("eval_ids") is None and spec.get("eval_ids"):
        data["eval_ids"] = spec["eval_ids"]
    if not data.get("applicability_model") and spec.get("applicability_model"):
        data["applicability_model"] = spec["applicability_model"]
    if not data.get("applicability_provider") and spec.get("applicability_provider"):
        data["applicability_provider"] = spec["applicability_provider"]
    if data.get("judge_mode") is None and spec.get("judge_mode"):
        data["judge_mode"] = spec["judge_mode"]
    return EvalRunSubmissionSchema(**data)


def split_applicability_model(run: EvalRun) -> tuple[str, str]:
    """Parse ``provider/model`` snapshot stored on the run."""
    raw = (run.applicability_model or "").strip()
    if "/" in raw:
        provider, model = raw.split("/", 1)
        provider, model = provider.strip().lower(), model.strip()
        if provider and model:
            return provider, model
    return default_applicability_provider(), default_applicability_model()


def run_gate_slots(run: EvalRun, eval_definition: EvalDefinition) -> list[dict[str, Any]]:
    """The applicability calls one pair of this run makes for this eval."""
    return gate_slots_for(run, eval_definition, gate_slot(*split_applicability_model(run)))


def most_judge_calls(run: EvalRun, evals: list[EvalDefinition]) -> int:
    most = 0
    for eval_definition in evals:
        most = max(most, len(slots_for(run, eval_definition)))
    return most


class EvalRunSubmissionService:
    """Validate and accept an eval run (heavy work continues in Celery)."""

    def submit(
        self, payload: EvalRunSubmissionSchema, *, skip_gate: bool = False
    ) -> EvalRunAcceptedSchema:
        if not skip_gate:
            AdmissionGate().check(queues.EVAL)
        try:
            job = SyntheticJob.objects.get(uuid=payload.synthetic_job_id)
        except SyntheticJob.DoesNotExist as exc:
            raise ValueError(f"Unknown synthetic_job_id: {payload.synthetic_job_id}") from exc

        payload = apply_job_eval_defaults(payload, job)

        transcripts_qs = job.transcripts.filter(status=TranscriptStatus.COMPLETED)
        if payload.transcript_uuids:
            transcripts_qs = transcripts_qs.filter(uuid__in=payload.transcript_uuids)
        transcripts = list(transcripts_qs)
        if not transcripts:
            raise ValueError("No completed transcripts selected for evaluation")

        evals = self._select_evals(payload)
        judge_source = payload.judge_source
        if judge_source is None:
            judge_source = JUDGE_SOURCE_OVERRIDE if payload.judges else JUDGE_SOURCE_CONFIGURED
        if judge_source == JUDGE_SOURCE_CONFIGURED and payload.judges:
            raise ValueError("judges is an override panel; send judge_source=override with it, or omit judges")
        judges = normalize_judges(payload.judges)
        app_model = payload.applicability_model or default_applicability_model()
        app_provider = (
            (payload.applicability_provider or default_applicability_provider())
            .strip()
            .lower()
        )
        evals, skipped_evals = self._runnable_evals(evals, bool(payload.eval_ids), judge_source, judges)
        eval_judges = resolve_eval_judges(evals, judge_source)
        gate_slots = resolve_eval_gates(evals, judge_source)

        # One pair per transcript×eval: a Celery task each in sync mode, a batch request each in batch mode
        tasks_total = len(transcripts) * len(evals)
        judge_mode = (payload.judge_mode or settings.JUDGE_MODE or JudgeMode.SYNC).strip().lower()
        if judge_mode not in JudgeMode.values:
            raise ValueError(f"judge_mode must be one of {', '.join(JudgeMode.values)}")

        with transaction.atomic():
            run = EvalRun.objects.create(
                name=payload.eval_run_name,
                synthetic_job=job,
                applicability_model=f"{app_provider}/{app_model}",
                judges=judges,
                judge_mode=judge_mode,
                judge_source=judge_source,
                eval_judges=eval_judges,
                gate_slots=gate_slots,
                tool_servers=tool_servers.endpoints(evals),
                commit_hash=self._latest_commit(evals),
            )

        from careerbench_runner.evals.tasks import start_eval_run

        start_eval_run.delay(
            str(run.uuid),
            [str(t.uuid) for t in transcripts],
            [str(e.content_id) for e in evals],
        )

        return EvalRunAcceptedSchema(
            eval_run_id=run.uuid,
            status=run.status,
            judge_mode=run.judge_mode,
            created_at=run.created_at,
            transcripts_total=len(transcripts),
            evals_total=len(evals),
            judges_total=most_judge_calls(run, evals),
            tasks_total=tasks_total,
            judge_source=judge_source,
            skipped_evals=skipped_evals,
        )

    @staticmethod
    def _select_evals(payload: EvalRunSubmissionSchema) -> list[EvalDefinition]:
        """The ticked evals, or every published one (proposed ones too with include_drafts) when none are given."""
        evals_qs = EvalDefinition.objects.exclude(status=ContentStatus.REMOVED)
        if not payload.include_drafts:
            evals_qs = evals_qs.filter(status=ContentStatus.PUBLISHED)
        if not payload.eval_ids:
            evals = list(evals_qs.order_by("slug"))
            if not evals:
                raise ValueError("No published evals selected")
            return evals
        evals = list(evals_qs.filter(content_id__in=payload.eval_ids))
        found = {e.content_id for e in evals}
        missing = [u for u in payload.eval_ids if u not in found]
        if missing:
            raise ValueError(
                "Unknown or unpublished eval_ids: "
                + ", ".join(sorted(str(u) for u in missing))
            )
        return evals

    @staticmethod
    def _runnable_evals(
        evals: list[EvalDefinition], named: bool, judge_source: str, judges: list[dict[str, Any]]
    ) -> tuple[list[EvalDefinition], list[dict[str, str]]]:
        """Evals declared as steps need what their steps use: tool servers bound, Anthropic judges, keys.

        A named eval that can't run here rejects the run. When every published eval was
        asked for, the ones that can't run here are left out (returned as skipped_evals),
        so an unbound tool server never blocks the rest of the bench.
        """
        problems: dict[Any, str] = {}
        for eval_definition in evals:
            slots = eval_judge_slots(eval_definition, judge_source, judges)
            problem = tool_servers.run_problem(eval_definition, slots)
            if problem:
                problems[eval_definition.pk] = problem
        if not problems:
            return evals, []
        if named:
            raise ValueError("; ".join(problems.values()))
        runnable = [e for e in evals if e.pk not in problems]
        skipped = [{"slug": e.slug, "reason": problems[e.pk]} for e in evals if e.pk in problems]
        if not runnable:
            raise ValueError("No published eval can run here: " + "; ".join(problems.values()))
        logger.info("Leaving out evals that can't run here: %s", "; ".join(problems.values()))
        return runnable, skipped

    @staticmethod
    def _latest_commit(evals: list[EvalDefinition]) -> str:
        for ev in evals:
            if ev.source_commit:
                return ev.source_commit
        return ""


class EvalRunBuilder:
    """Create pending EvalResult stubs (one per transcript×eval); no LLM work."""

    def create_stubs(
        self,
        run: EvalRun,
        transcript_uuids: list[str],
        eval_content_ids: list[str],
    ) -> bool:
        if EvalResult.objects.filter(eval_run=run).exists():
            return True
        transcripts = list(
            Transcript.objects.filter(
                parent_job=run.synthetic_job,
                uuid__in=transcript_uuids,
                status=TranscriptStatus.COMPLETED,
            ).order_by("pk")
        )
        evals = list(
            EvalDefinition.objects.filter(content_id__in=eval_content_ids).order_by("pk")
        )
        created = False
        buf: list[EvalResult] = []
        # Eval-major: rows are dispatched and batched in pk order, so all of one eval's
        # pairs run back to back and its rubric prefix stays in the provider's prompt cache.
        for ev in evals:
            for row in transcripts:
                buf.append(
                    EvalResult(
                        eval_run=run,
                        transcript=row,
                        eval_definition=ev,
                        eval_tree=ev.content_hash,
                        applicable=True,
                        status=EvalResultStatus.PENDING,
                    )
                )
                if len(buf) >= 2_000:
                    EvalResult.objects.bulk_create(buf)
                    created = True
                    buf = []
        if buf:
            EvalResult.objects.bulk_create(buf)
            created = True
        return created


def materialize_judge_rows(
    stub: EvalResult,
    judges: list[dict[str, Any]],
    app_reasoning: str,
) -> list[EvalResult]:
    """Turn a gated-in stub into one in-progress row per judge slot (the stub is the first).

    ``judges`` are slots from ``evals.judges.slots_for``: repeated votes by one model differ by ``vote_index``.
    """
    first = judges[0]
    EvalResult.objects.filter(pk=stub.pk).update(
        applicable=True,
        applicability_reasoning=app_reasoning,
        judge_provider=first["provider"],
        judge_model=first["model_identifier"],
        vote_index=first.get("vote_index", 0),
        effort=first.get("effort") or "",
        status=EvalResultStatus.IN_PROGRESS,
        updated_at=timezone.now(),  # QuerySet.update skips auto_now; the sweeper ages rows by it
    )
    stub.refresh_from_db()
    rows = [stub]
    for judge in judges[1:]:
        # A redelivery of a pair that already materialised must reuse the row.
        # Creating again would charge a second judge call and double-count the vote.
        row, _created = EvalResult.objects.get_or_create(
            eval_run=stub.eval_run,
            transcript=stub.transcript,
            eval_definition=stub.eval_definition,
            judge_provider=judge["provider"],
            judge_model=judge["model_identifier"],
            vote_index=judge.get("vote_index", 0),
            defaults={
                "eval_tree": stub.eval_tree,
                "effort": judge.get("effort") or "",
                "applicable": True,
                "applicability_reasoning": app_reasoning,
                "status": EvalResultStatus.IN_PROGRESS,
            },
        )
        rows.append(row)
    return rows


def write_judge_outcome(result: EvalResult, outcome: Any) -> None:
    """Record one judge call's verdict (and usage), or its failure, on its row."""
    from careerbench_runner.evals.token_updates import cost_for_usage, stage_usage_updates
    from careerbench_runner.llm.usage import LLMUsage

    now = timezone.now()
    if isinstance(outcome, BaseException):
        logger.error(
            "Judge failed result=%s provider=%s model=%s",
            result.uuid,
            result.judge_provider,
            result.judge_model,
            exc_info=outcome,
        )
        EvalResult.objects.filter(pk=result.pk).update(
            status=EvalResultStatus.COMPLETED,
            passed=None,
            error=True,
            reasoning=f"Judge call or parse failed: {outcome}",
            details=getattr(outcome, "output", None) or {},
            tool_calls=getattr(outcome, "tool_calls", []),
            completed_at=now,
        )
        return
    verdict, usage = outcome if isinstance(outcome, tuple) else (outcome, LLMUsage())
    cost = cost_for_usage(usage, result.judge_model or "")
    EvalResult.objects.filter(pk=result.pk).update(
        status=EvalResultStatus.COMPLETED,
        passed=verdict.passed,
        error=False,
        reasoning=verdict.reasoning.strip(),
        completed_at=now,
        **stage_usage_updates(usage, "judge", cost=cost),
    )


def write_dag_outcome(result: EvalResult, outcome: Any, charged: set[int]) -> None:
    """Record one judge slot's run of a DAG eval: its verdict or error, every step, every tool call.

    A step shared by every slot is one call, so its tokens and cost go on the first row that
    records it; ``charged`` holds the steps already recorded for this pair.
    """
    from careerbench_runner.evals.token_updates import cost_for_usage, stage_usage_updates
    from careerbench_runner.llm.usage import LLMUsage, usage_from_batch_dict

    usage = LLMUsage()
    cost = 0.0
    for run in outcome.steps.values():
        if id(run) in charged or not run.usage:
            continue
        charged.add(id(run))
        # A step's usage dict uses LLMUsage's names: cache reads and writes apart from the input.
        step_usage = usage_from_batch_dict(run.usage)
        usage += step_usage
        if run.type == "llm":
            cost += cost_for_usage(step_usage, run.model.partition("/")[2])
    EvalResult.objects.filter(pk=result.pk).update(
        status=EvalResultStatus.COMPLETED,
        applicable=outcome.applicable,
        passed=outcome.passed if outcome.applicable else None,
        error=bool(outcome.error),
        reasoning=(f"DAG step failed: {outcome.error}" if outcome.error else outcome.reasoning),
        details=outcome.details(),
        tool_calls=outcome.tool_calls(),
        completed_at=timezone.now(),
        **stage_usage_updates(usage, "judge", cost=cost),
    )


class EvalPairExecutor:
    """Applicability then parallel panel judges for one transcript×eval stub (or an eval's steps)."""

    def execute(self, stub: EvalResult) -> EvalResult:
        run = stub.eval_run
        judges = slots_for(run, stub.eval_definition)
        if not judges:
            raise ValueError("EvalRun has empty judge panel")
        gates = run_gate_slots(run, stub.eval_definition)

        EvalResult.objects.filter(pk=stub.pk).update(
            status=EvalResultStatus.IN_PROGRESS, updated_at=timezone.now()  # the sweeper ages rows by it
        )
        stub.refresh_from_db()

        transcript_text = format_transcript(stub.transcript)
        if stub.eval_definition.dag:
            return self._execute_dag(stub, judges, transcript_text)
        try:
            app, gate_usage, gate_cost = async_to_sync(run_gate)(
                stub.eval_definition.applicability_body, transcript_text, gates
            )
        except Exception as exc:
            logger.exception(
                "Applicability failed transcript=%s eval=%s",
                stub.transcript.uuid,
                stub.eval_definition.slug,
            )
            EvalResult.objects.filter(pk=stub.pk).update(
                applicable=True,
                applicability_reasoning=f"Applicability error: {exc}",
                judge_provider=judges[0]["provider"],
                judge_model=judges[0]["model_identifier"],
                status=EvalResultStatus.COMPLETED,
                passed=None,
                error=True,
                reasoning="Applicability gate failed",
                completed_at=timezone.now(),
            )
            stub.refresh_from_db()
            return stub

        gate_updates = self._applicability_usage_updates(gate_usage, gate_cost)
        if not app.applicable:
            EvalResult.objects.filter(pk=stub.pk).update(
                applicable=False,
                applicability_reasoning=app.reasoning.strip(),
                judge_provider="",
                judge_model="",
                status=EvalResultStatus.COMPLETED,
                passed=None,
                error=False,
                completed_at=timezone.now(),
                **gate_updates,
            )
            stub.refresh_from_db()
            return stub

        app_reasoning = app.reasoning.strip()
        if gate_updates:
            EvalResult.objects.filter(pk=stub.pk).update(**gate_updates)
            stub.refresh_from_db()
        results = materialize_judge_rows(stub, judges, app_reasoning)
        self._run_judges_parallel(results, transcript_text)
        stub.refresh_from_db()
        return stub

    @staticmethod
    def _applicability_usage_updates(usage: Any, cost: float) -> dict:
        from careerbench_runner.evals.token_updates import stage_usage_updates
        from careerbench_runner.llm.usage import LLMUsage

        if not isinstance(usage, LLMUsage) or (
            usage.input_tokens == 0
            and usage.output_tokens == 0
            and usage.cache_read_input_tokens == 0
            and usage.cache_write_tokens == 0
            and usage.reasoning_tokens == 0
        ):
            return {}
        return stage_usage_updates(usage, "applicability", cost=cost)

    @staticmethod
    def _execute_dag(stub: EvalResult, judges: list[dict[str, Any]], transcript_text: str) -> EvalResult:
        """An eval declared as steps: one row per judge slot, the shared steps run once."""
        from careerbench_runner.evals.dag.executor import run_pair
        from careerbench_runner.evals.dag.spec import parse_spec
        from careerbench_runner.evals.dag.steps import Slot

        rows = materialize_judge_rows(stub, judges, "Decided by the eval's steps.")
        slots = [Slot(provider=row.judge_provider, model=row.judge_model, effort=row_effort(row)) for row in rows]
        try:
            spec = parse_spec(stub.eval_definition.dag)
            outcomes = async_to_sync(run_pair)(spec, transcript_text, slots, stub.eval_tree)
        except Exception as exc:  # noqa: BLE001 - recorded on the rows
            logger.exception("DAG eval failed transcript=%s eval=%s", stub.transcript.uuid, stub.eval_definition.slug)
            for row in rows:
                write_judge_outcome(row, exc)
        else:
            charged: set[int] = set()
            for row, outcome in zip(rows, outcomes, strict=True):
                write_dag_outcome(row, outcome, charged)
        stub.refresh_from_db()
        return stub

    @staticmethod
    def _run_judges_parallel(
        results: list[EvalResult],
        transcript_text: str,
    ) -> None:
        judge_body = results[0].eval_definition.judge_body
        # A row with no effort of its own loads the parent run. refresh_from_db
        # dropped that cache, and the load has to happen before the event loop:
        # inside the gather it raises SynchronousOnlyOperation and fails the pair.
        efforts = [row_effort(result) for result in results]

        async def _gather() -> list[Any]:
            return await asyncio.gather(
                *[
                    run_judge(
                        judge_body,
                        transcript_text,
                        result.judge_provider,
                        result.judge_model,
                        efforts[index],
                    )
                    for index, result in enumerate(results)
                ],
                return_exceptions=True,
            )

        outcomes = async_to_sync(_gather)()
        for result, outcome in zip(results, outcomes, strict=True):
            write_judge_outcome(result, outcome)


class EvalDispatcher:
    def dispatch(self, results: list[EvalResult]) -> None:
        from django.conf import settings

        from careerbench_runner.evals.tasks import run_eval_pair

        pending = [result for result in results if result.status == EvalResultStatus.PENDING]
        if not pending:
            return
        if settings.EVAL_DISPATCH_SEQUENTIAL:
            from celery import chain

            # One pair at a time for this run, even when worker-eval concurrency > 1. Immutable
            # signatures: a chain otherwise passes each task's return value to the next one.
            chain(*[run_eval_pair.si(str(result.uuid)) for result in pending]).delay()
            return
        for result in pending:
            run_eval_pair.delay(str(result.uuid))


class EvalRunReconciler:
    def reconcile(self, result: EvalResult) -> None:
        self.reconcile_run(result.eval_run_id)

    def reconcile_run(self, run: EvalRun | uuid.UUID | int) -> None:
        """Derive the run's status from its rows; emit the terminal signal once it settles."""
        pk = run.pk if isinstance(run, EvalRun) else run
        with transaction.atomic():
            locked = EvalRun.objects.select_for_update().get(pk=pk)
            terminal = self._settle(locked)
        if terminal:
            _emit_eval_run_terminal(locked)

    @staticmethod
    def _settle(run: EvalRun) -> bool:
        """Derive the run status from its results; True once this call made the run terminal.

        A run that is already terminal stays put, so a second finalizer does not
        emit ``eval_run_terminal`` again.
        """
        if run.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.PARTIAL):
            return False
        statuses = list(run.results.values_list("status", flat=True))
        if not statuses:
            return False
        if (
            EvalResultStatus.PENDING in statuses
            or EvalResultStatus.IN_PROGRESS in statuses
        ):
            if run.status == JobStatus.PENDING:
                run.mark_in_progress()
            return False

        rows = list(run.results.values_list("applicable", "passed", "error", "status"))
        if all(not a for a, _, _, _ in rows):
            run.mark_completed()
            return True

        applicable = [(a, p, e, s) for a, p, e, s in rows if a]
        errors = [
            r
            for r in applicable
            if r[2] or r[3] == EvalResultStatus.FAILED
        ]
        failed_status = [
            s for s in statuses if s == EvalResultStatus.FAILED
        ]
        if failed_status and len(failed_status) == len(statuses):
            run.mark_failed()
        elif errors and len(errors) == len(applicable):
            run.mark_failed()
        elif errors or failed_status:
            run.mark_partial()
        else:
            run.mark_completed()
        return True


class EvalRunCancelService:
    """Stop a run: cancel its open provider batches, fail what is still pending, settle."""

    def cancel(self, run_uuid: uuid.UUID) -> EvalRunCancelSchema:
        try:
            run = EvalRun.objects.get(uuid=run_uuid)
        except EvalRun.DoesNotExist as exc:
            raise ValueError(f"Unknown eval_run_id: {run_uuid}") from exc
        if run.status not in (JobStatus.PENDING, JobStatus.IN_PROGRESS):
            raise EvalRunNotCancelable(f"Eval run is already {run.status}")
        from careerbench_runner.evals.batching import JudgeBatchService

        batches = JudgeBatchService().cancel(run) if run.judge_mode == JudgeMode.BATCH else 0
        # Synchronous pairs already picked up by a worker finish on their own and
        # overwrite the row; everything still waiting is closed here.
        canceled = EvalResult.objects.filter(
            eval_run=run, status__in=[EvalResultStatus.PENDING, EvalResultStatus.IN_PROGRESS]
        ).update(status=EvalResultStatus.FAILED, error=True, passed=None, reasoning="Canceled", completed_at=timezone.now())
        EvalRunReconciler().reconcile_run(run)
        run.refresh_from_db()
        return EvalRunCancelSchema(eval_run_id=run.uuid, status=run.status, results_canceled=canceled, batches_canceled=batches)


class EvalRunNotCancelable(ValueError):
    """The run is already terminal."""


def _emit_eval_run_terminal(run: EvalRun) -> None:
    """Tell whoever listens (an extension's loop, for one) without ever breaking the reconciler."""
    for receiver, result in eval_run_terminal.send_robust(sender=EvalRun, run=run):
        if isinstance(result, Exception):
            logger.error("eval_run_terminal receiver %r failed for run %s", receiver, run.uuid, exc_info=result)


def _totals_schema(buckets: BucketCounts) -> EvalRunTotalsSchema:
    """Counts are per conversation × eval pair, each pair's verdict decided by majority vote."""
    return EvalRunTotalsSchema(
        tasks_total=buckets.tasks_total,
        tasks_pending=buckets.tasks_pending,
        tasks_completed=buckets.tasks_completed,
        passed=buckets.passed,
        failed=buckets.failed,
        not_applicable=buckets.not_applicable,
        errors=buckets.errors,
    )


class EvalRunRetrievalService:
    def list_runs(
        self,
        synthetic_job_id: uuid.UUID | None = None,
        status: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> PaginatedEvalRunsSchema:
        qs = EvalRun.objects.select_related("synthetic_job").order_by("-created_at")
        if synthetic_job_id is not None:
            qs = qs.filter(synthetic_job__uuid=synthetic_job_id)
        if status:
            qs = qs.filter(status=status)
        total = qs.count()
        page = max(1, page)
        page_size = max(1, min(page_size, 200))
        start = (page - 1) * page_size
        page_runs = list(qs[start : start + page_size])
        totals_by_run = pair_buckets(EvalResult.objects.filter(eval_run__in=page_runs), ("eval_run_id",))
        items = [
            EvalRunListItemSchema(
                eval_run_id=run.uuid,
                eval_run_name=run.name,
                status=run.status,
                synthetic_job_id=run.synthetic_job.uuid,
                commit_hash=run.commit_hash or None,
                judges=[JudgeSpecSchema(**j) for j in (run.judges or [])],
                judge_mode=run.judge_mode,
                applicability_model=run.applicability_model,
                created_at=run.created_at,
                completed_at=run.completed_at,
                totals=_totals_schema(totals_by_run.get((run.pk,), BucketCounts())),
            )
            for run in page_runs
        ]
        return PaginatedEvalRunsSchema(page=page, page_size=page_size, total=total, items=items)

    def retrieve(
        self,
        run_uuid: uuid.UUID,
        page: int = 1,
        page_size: int = 50,
    ) -> EvalRunRetrievalSchema:
        try:
            run = EvalRun.objects.select_related("synthetic_job").get(uuid=run_uuid)
        except EvalRun.DoesNotExist as exc:
            raise ValueError(f"Unknown eval_run_id: {run_uuid}") from exc

        qs = run.results.select_related("transcript", "eval_definition").order_by(
            "created_at"
        )
        total = qs.count()
        page = max(1, page)
        page_size = max(1, min(page_size, 200))
        start = (page - 1) * page_size
        items = list(qs[start : start + page_size])


        return EvalRunRetrievalSchema(
            eval_run_id=run.uuid,
            status=run.status,
            eval_run_name=run.name,
            synthetic_job_id=run.synthetic_job.uuid,
            commit_hash=run.commit_hash or None,
            judges=[JudgeSpecSchema(**j) for j in (run.judges or [])],
            judge_mode=run.judge_mode,
            applicability_model=run.applicability_model,
            tool_servers=run.tool_servers,
            created_at=run.created_at,
            completed_at=run.completed_at,
            totals=_totals_schema(overall_buckets(run.results.all())),
            batches=[batch_to_schema(b) for b in run.batches.all()],
            results=PaginatedEvalResultsSchema(
                page=page,
                page_size=page_size,
                total=total,
                items=[self._result_to_schema(r) for r in items],
            ),
        )

    @staticmethod
    def _result_to_schema(result: EvalResult) -> EvalResultItemSchema:
        return EvalResultItemSchema(
            uuid=result.uuid,
            transcript_uuid=result.transcript.uuid,
            eval_id=result.eval_definition.content_id,
            eval_slug=result.eval_definition.slug,
            eval_tree=result.eval_tree,
            judge_provider=result.judge_provider or None,
            judge_model=result.judge_model or None,
            vote_index=result.vote_index,
            status=result.status,
            applicable=result.applicable,
            applicability_reasoning=result.applicability_reasoning or None,
            passed=result.passed,
            error=result.error,
            reasoning=result.reasoning or None,
            tool_calls=result.tool_calls,
            details=result.details,
            applicability_prompt_tokens=result.applicability_prompt_tokens,
            applicability_cached_tokens=result.applicability_cached_tokens,
            applicability_completion_tokens=result.applicability_completion_tokens,
            applicability_reasoning_tokens=result.applicability_reasoning_tokens,
            judge_prompt_tokens=result.judge_prompt_tokens,
            judge_cached_tokens=result.judge_cached_tokens,
            judge_completion_tokens=result.judge_completion_tokens,
            judge_reasoning_tokens=result.judge_reasoning_tokens,
            cache_write_tokens=result.cache_write_tokens or {},
            created_at=result.created_at,
            completed_at=result.completed_at,
        )


def batch_to_schema(batch: JudgeBatch) -> JudgeBatchSchema:
    return JudgeBatchSchema(
        batch_id=batch.uuid,
        provider=batch.provider,
        model=batch.model,
        stage=batch.stage,
        attempt=batch.attempt,
        provider_batch_id=batch.provider_batch_id or None,
        status=batch.status,
        requests_total=batch.requests_total,
        requests_succeeded=batch.requests_succeeded,
        requests_errored=batch.requests_errored,
        requests_expired=batch.requests_expired,
        requests_canceled=batch.requests_canceled,
        submitted_at=batch.submitted_at,
        ended_at=batch.ended_at,
        error=batch.error or None,
    )
