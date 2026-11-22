"""Per-queue admission control for new work."""
from __future__ import annotations

from django.conf import settings
from django.db.models import Q

from careerbench_runner.core.errors import CareerBenchError
from careerbench_runner.jobs import queues
from careerbench_runner.jobs.enums import EvalResultStatus, JudgeMode, TranscriptStatus


class ConcurrencyLimitReached(CareerBenchError):
    """Raised when a queue's admission cap (MAX_CONCURRENT_<QUEUE>) is exceeded."""

    def __init__(self, active_tasks: int, max_concurrent_tasks: int, queue: str | None = None) -> None:
        self.active_tasks = active_tasks
        self.max_concurrent_tasks = max_concurrent_tasks
        self.queue = queue
        where = f" on queue {queue}" if queue else ""
        super().__init__(f"Maximum concurrent Celery tasks reached{where} ({active_tasks}/{max_concurrent_tasks}).")


class AdmissionGate:
    """Cap pending/in-progress work units per queue.

    - generation queues: ``Transcript`` rows whose job targets an interface routed to
      that queue (``jobs.run_transcript``)
    - ``eval``: ``EvalResult`` rows (``evals.run_pair`` stubs / judges). Of a
      batch-mode run, only the judge rows on a provider without a batch client
      (``evals.run_judge_row``): the rest wait on a provider batch that beat polls.

    Batch size is not gated; a large batch may enqueue many tasks, but new
    submissions 429 while that queue's pool is saturated. Other queues are
    unaffected, so a busy generation queue never blocks evaluation.

    The cap for a queue is ``MAX_CONCURRENT_<QUEUE>`` (``MAX_CONCURRENT_GEN_MCP``),
    falling back to ``MAX_CONCURRENT_CELERY_TASKS``.
    """

    def __init__(self, max_concurrent: int | None = None) -> None:
        # Explicit override applies to every queue (tests / one-off scripts).
        self.max_concurrent = max_concurrent

    def cap_for(self, queue: str) -> int:
        if self.max_concurrent is not None:
            return self.max_concurrent
        if not self._is_gated(queue):
            raise ValueError(f"No admission cap for queue {queue!r}")
        return int(
            getattr(settings, queues.concurrency_setting_name(queue), settings.MAX_CONCURRENT_CELERY_TASKS)
        )

    def current_active_count(self, queue: str) -> int:
        """Pending and in-progress rows, minus those left in progress by a task that is gone.

        Those stuck rows are only failed when ``jobs.sweep_stuck`` next runs (every
        other day); until then they must not hold the queue shut.

        A batch-mode run's rows count only once a Celery task judges them, so a
        run waiting hours on its provider batches does not block new evaluations.
        """
        from careerbench_runner.jobs.models import EvalResult, Transcript
        from careerbench_runner.jobs.sweeper import stuck_before, stuck_eval_rows, stuck_transcripts
        from careerbench_runner.llm.batch import batch_providers

        cutoff = stuck_before()
        if queue == queues.EVAL:
            on_workers = Q(eval_run__judge_mode=JudgeMode.SYNC) | (
                ~Q(judge_provider="") & ~Q(judge_provider__in=batch_providers())
            )
            return EvalResult.objects.filter(
                on_workers, status__in=[EvalResultStatus.PENDING, EvalResultStatus.IN_PROGRESS]
            ).exclude(stuck_eval_rows(cutoff)).count()
        kinds = self._kinds_for(queue)
        return Transcript.objects.filter(
            status__in=[TranscriptStatus.PENDING, TranscriptStatus.IN_PROGRESS],
            parent_job__target__interface__in=kinds,
        ).exclude(stuck_transcripts(cutoff)).count()

    def check(self, queue: str) -> None:
        cap = self.cap_for(queue)
        active = self.current_active_count(queue)
        if active >= cap:
            raise ConcurrencyLimitReached(active, cap, queue)

    @staticmethod
    def _kinds_for(queue: str) -> tuple[str, ...]:
        from careerbench_runner.targets.registry import registry

        kinds = registry.for_queue(queue)
        if not kinds:
            raise ValueError(f"Not a generation queue: {queue!r}")
        return kinds

    def _is_gated(self, queue: str) -> bool:
        if queue == queues.EVAL:
            return True
        from careerbench_runner.targets.registry import registry

        return bool(registry.for_queue(queue))
