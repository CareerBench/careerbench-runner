"""Celery tasks for eval runs."""
from __future__ import annotations

import logging

from celery import shared_task
from django.utils import timezone

from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, JudgeMode
from careerbench_runner.jobs.models import EvalResult, EvalRun, JudgeBatch
from careerbench_runner.evals.services import EvalDispatcher, EvalPairExecutor, EvalRunBuilder, EvalRunReconciler, write_judge_outcome

logger = logging.getLogger(__name__)


@shared_task(bind=True, name="evals.start_eval_run", acks_late=True, reject_on_worker_lost=True)
def start_eval_run(
    self,
    run_uuid: str,
    transcript_uuids: list[str],
    eval_content_ids: list[str],
) -> None:
    """Create pending stubs, then one pair task each (sync) or the applicability batch (batch mode).

    Batch mode submits for one time-boxed slice and re-enqueues itself while stubs
    are still pending: a 159k-pair run takes over an hour to submit, longer than
    the soft time limit and the broker's visibility timeout.
    """
    run = EvalRun.objects.get(uuid=run_uuid)
    run.mark_in_progress()
    try:
        created = EvalRunBuilder().create_stubs(
            run,
            transcript_uuids,
            eval_content_ids,
        )
        if created:
            if run.judge_mode == JudgeMode.BATCH:
                from careerbench_runner.evals.batching import JudgeBatchService, submit_deadline

                if not JudgeBatchService().start(run, deadline=submit_deadline()):
                    start_eval_run.delay(run_uuid, [], [])
            else:
                stubs = list(
                    EvalResult.objects.filter(
                        eval_run=run, status=EvalResultStatus.PENDING
                    ).select_related("transcript", "eval_definition", "eval_run")
                )
                EvalDispatcher().dispatch(stubs)
        else:
            EvalRun.objects.filter(pk=run.pk).update(
                status=JobStatus.COMPLETED,
                completed_at=timezone.now(),
            )
    except Exception:
        logger.exception("start_eval_run failed for %s", run_uuid)
        if JudgeBatch.objects.filter(eval_run=run).exists():
            # Batches are out and beat keeps ingesting them; the pending stubs stay
            # pending so start_eval_run(run_uuid, [], []) can submit the rest.
            return
        EvalRun.objects.filter(pk=run.pk).update(
            status=JobStatus.FAILED,
            completed_at=timezone.now(),
        )


# acks_late + reject_on_worker_lost: a judge run that dies with its worker (OOM,
# spot reclaim, deploy) is redelivered instead of leaving the pair pending forever.
# A pair that already finished is left alone. One that died mid-flight is re-run;
# extra panel rows are reused rather than created again, and at worst one judge
# call is paid twice.
@shared_task(bind=True, name="evals.run_pair", acks_late=True, reject_on_worker_lost=True)
def run_eval_pair(self, result_uuid: str) -> None:
    """Applicability + parallel judges for one transcript×eval stub."""
    result = EvalResult.objects.select_related(
        "transcript", "eval_definition", "eval_run"
    ).get(uuid=result_uuid)
    if result.status in (EvalResultStatus.COMPLETED, EvalResultStatus.FAILED):
        logger.info("Eval pair %s redelivered after it finished (%s); leaving it", result_uuid, result.status)
        EvalRunReconciler().reconcile(result)
        return
    EvalResult.objects.filter(pk=result.pk).update(celery_task_id=self.request.id)
    try:
        EvalPairExecutor().execute(result)
    except Exception:
        logger.exception("Eval pair %s failed", result_uuid)
        EvalResult.objects.filter(pk=result.pk).update(
            status=EvalResultStatus.FAILED,
            error=True,
            passed=None,
            completed_at=timezone.now(),
        )
        # Any sibling judge rows left in_progress for this pair
        EvalResult.objects.filter(
            eval_run_id=result.eval_run_id,
            transcript_id=result.transcript_id,
            eval_definition_id=result.eval_definition_id,
            status=EvalResultStatus.IN_PROGRESS,
        ).update(
            status=EvalResultStatus.FAILED,
            error=True,
            passed=None,
            completed_at=timezone.now(),
        )
    finally:
        result.refresh_from_db()
        EvalRunReconciler().reconcile(result)


@shared_task(bind=True, name="evals.run_judge_row", acks_late=True, reject_on_worker_lost=True)
def run_judge_row(self, result_uuid: str) -> None:
    """One judge call for one already-materialised row of a batch-mode run: a provider without a
    batch API, or an eval whose judge calls tools or has an output.schema.json (the Batch API
    can't run a tool loop, and its requests use the fixed verdict schema)."""
    from asgiref.sync import async_to_sync

    from careerbench_runner.evals.executor import row_effort, run_judge
    from careerbench_runner.evals.transcript import format_transcript

    result = EvalResult.objects.select_related("transcript", "eval_definition", "eval_run").get(uuid=result_uuid)
    EvalResult.objects.filter(pk=result.pk).update(celery_task_id=self.request.id)
    eval_definition = result.eval_definition
    try:
        outcome = async_to_sync(run_judge)(
            eval_definition.judge_body,
            format_transcript(result.transcript),
            result.judge_provider,
            result.judge_model,
            row_effort(result),
            eval_definition.judge_tools,
            eval_definition.output_schema,
        )
    except Exception as exc:  # noqa: BLE001 - recorded on the row
        outcome = exc
    write_judge_outcome(result, outcome)
    result.refresh_from_db()
    EvalRunReconciler().reconcile(result)


@shared_task(name="evals.poll_batches")
def poll_batches() -> int:
    """Beat: ingest the judge batches the providers report ended; a no-op when none is open."""
    from careerbench_runner.evals.batching import JudgeBatchService

    return JudgeBatchService().poll()
