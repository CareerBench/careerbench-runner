"""Auto-evaluation: chain the default eval run onto a finished synthetic job.

Connected to ``jobs.signals.job_terminal`` in ``EvalsConfig.ready()``. The
sender uses ``send_robust``, so a failure here is logged without breaking the
job reconciler.
"""
from __future__ import annotations

import logging

from careerbench_runner.jobs.enums import JobStatus

logger = logging.getLogger(__name__)


def start_auto_eval(sender, *, job, **kwargs) -> None:
    """Submit the default eval run for an ``auto_evaluate`` job.

    Skips manual jobs, jobs that ended with nothing judgeable, and jobs that
    already have an eval run (a resumed job settles a second time and must not
    be double-judged).
    """
    from careerbench_runner.evals.schemas import EvalRunSubmissionSchema
    from careerbench_runner.evals.services import EvalRunSubmissionService

    if not job.auto_evaluate:
        return
    if job.status not in (JobStatus.COMPLETED, JobStatus.PARTIAL):
        return
    if job.eval_runs.exists():
        return

    payload = EvalRunSubmissionSchema(
        eval_run_name=f"{job.name or str(job.uuid)[:8]} auto-eval",
        synthetic_job_id=job.uuid,
    )
    try:
        accepted = EvalRunSubmissionService().submit(payload, skip_gate=True)
    except ValueError as exc:
        # No completed transcripts or no published evals loaded: nothing to judge.
        logger.warning("Auto-eval skipped for job %s: %s", job.uuid, exc)
        return
    logger.info(
        "Auto-eval run %s submitted for job %s (%s judge tasks)",
        accepted.eval_run_id,
        job.uuid,
        accepted.tasks_total,
    )
