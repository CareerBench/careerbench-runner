"""Batch-mode judging: the eval run as provider batches instead of one call per pair.

Two stages. Stage 1 submits the applicability checks for every pair whose eval has
a gate (pairs without one are applicable by definition). When stage 1 has ended,
stage 2 materialises the judge rows for every pair that passed and submits one
judge request per row. Each stage is one batch per provider and model; a
provider without a batch client (``llm.batch.batch_client_for`` returns None)
is served synchronously, as one Celery task per row, inside the same run. A gate
with several judges (its applicability.md ``judge_config``) is decided
synchronously too, since its votes have to be counted together. An eval
declared as steps runs as a whole pair, synchronously, outside both stages.

Beat calls :meth:`JudgeBatchService.poll` every ``JUDGE_BATCH_POLL_S``: ended
batches are ingested, requests the provider failed or expired are resubmitted
once, and the run finishes through the same reconciler and ``eval_run_terminal``
signal as the synchronous path.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from pydantic import ValidationError

from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.evals.executor import row_effort, run_gate
from careerbench_runner.evals.judges import slots_for
from careerbench_runner.evals.schemas import ApplicabilityVerdict, JudgeVerdict
from careerbench_runner.evals.transcript import cache_prefix_chars, format_transcript, split_transcript_prompt
from careerbench_runner.jobs.enums import EvalResultStatus, JudgeBatchStage, JudgeBatchStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun, JudgeBatch
from careerbench_runner.llm.anthropic_client import THINKING_MAX_TOKENS
from careerbench_runner.llm.batch import (
    MAX_BYTES_PER_BATCH,
    MAX_REQUESTS_PER_BATCH,
    BaseBatchClient,
    BatchOutcome,
    BatchRequest,
    batch_client_for,
    chunk_requests,
)
from careerbench_runner.llm.usage import LLMUsage, usage_from_batch_dict

logger = logging.getLogger(__name__)

APPLICABILITY_MAX_TOKENS = 1000
JUDGE_MAX_TOKENS = 2000
# Pairs gated at once when their gate can't go in a batch; a panel gate makes one call per member.
SYNC_GATE_CONCURRENCY = 8


def _judge_batch_request(row: EvalResult, judge_body: str, transcript_text: str, model: str) -> BatchRequest:
    effort = row_effort(row)
    prefix, suffix = split_transcript_prompt(judge_body, transcript_text)
    return BatchRequest(
        custom_id=custom_id(JudgeBatchStage.JUDGE, row),
        prompt=prefix + suffix,
        model=model,
        schema=JudgeVerdict,
        max_tokens=THINKING_MAX_TOKENS if effort else JUDGE_MAX_TOKENS,
        effort=effort,
        cacheable_prefix_chars=cache_prefix_chars(prefix),
    )


def _gate_batch_request(row: EvalResult, applicability_body: str, transcript_text: str, gate: dict) -> BatchRequest:
    effort = gate.get("effort")
    prefix, suffix = split_transcript_prompt(applicability_body, transcript_text)
    return BatchRequest(
        custom_id=custom_id(JudgeBatchStage.APPLICABILITY, row),
        prompt=prefix + suffix,
        model=gate["model_identifier"],
        schema=ApplicabilityVerdict,
        max_tokens=THINKING_MAX_TOKENS if effort else APPLICABILITY_MAX_TOKENS,
        effort=effort,
        cacheable_prefix_chars=cache_prefix_chars(prefix),
    )


def submit_deadline() -> float:
    """When a submitting task stops and leaves the rest to its continuation.

    Half the soft time limit: a chunk takes minutes to build and upload, so the
    slice ends well before the limit and before the broker's visibility timeout
    redelivers an acks_late task that is still running.
    """
    return time.monotonic() + settings.CELERY_TASK_SOFT_TIME_LIMIT / 2


def _past(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def custom_id(stage: str, row: EvalResult) -> str:
    return f"{'app' if stage == JudgeBatchStage.APPLICABILITY else 'judge'}-{row.uuid}"


def row_uuid(custom: str) -> uuid.UUID:
    return uuid.UUID(custom.split("-", 1)[1])


def describe_prompt_cache(usage: LLMUsage) -> str:
    """"1200 read, 300 written, 500 uncached prompt tokens (60% read from cache)"."""
    total_prompt = usage.input_tokens + usage.cache_read_input_tokens + usage.cache_write_tokens
    read_share = usage.cache_read_input_tokens / total_prompt if total_prompt else 0.0
    return (
        f"{usage.cache_read_input_tokens} read, {usage.cache_write_tokens} written, "
        f"{usage.input_tokens} uncached prompt tokens ({read_share:.0%} read from cache)"
    )


def log_prompt_cache_usage(batch: JudgeBatch, usage_per_eval: dict[int, LLMUsage]) -> None:
    """Log how much of an ingested batch's prompt came from the provider's prompt cache, per batch and per eval.

    Batch cache hits are best-effort; these lines are how a low hit rate shows up.
    """
    if not usage_per_eval:
        return
    batch_total = LLMUsage()
    for usage in usage_per_eval.values():
        batch_total += usage
    logger.info(
        "Prompt cache, batch %s (%s %s/%s, run %s): %s",
        batch.provider_batch_id, batch.stage, batch.provider, batch.model, batch.eval_run_id,
        describe_prompt_cache(batch_total),
    )
    slugs = dict(EvalDefinition.objects.filter(pk__in=list(usage_per_eval)).values_list("pk", "slug"))
    for eval_definition_id, usage in usage_per_eval.items():
        slug = slugs.get(eval_definition_id, eval_definition_id)
        logger.info("Prompt cache, batch %s, eval %s: %s", batch.provider_batch_id, slug, describe_prompt_cache(usage))


class JudgeBatchService:
    """Start, poll, ingest and cancel the batches of batch-mode eval runs."""

    def __init__(self, client_factory: Callable[[str], BaseBatchClient | None] | None = None) -> None:
        # Resolved at call time so a test can swap the module's factory for a fake.
        self.client_for = client_factory or (lambda provider: batch_client_for(provider))

    # ── stage 1 ──────────────────────────────────────────────────────────────

    def start(self, run: EvalRun, stubs: Iterable[EvalResult] | None = None, deadline: float | None = None) -> bool:
        """Take a run's fresh stubs through the applicability gate, batched where possible.

        Returns False when ``deadline`` passed with stubs still pending: the caller
        runs ``start`` again to continue from them.
        """
        from careerbench_runner.evals.services import run_gate_slots

        texts: dict[int, str] = {}
        # One batch per gate model. Running totals: summing r.size on every append re-encodes every prompt (quadratic).
        requests: dict[tuple[str, str], list[BatchRequest]] = defaultdict(list)
        request_pks: dict[tuple[str, str], list[int]] = defaultdict(list)
        request_bytes: dict[tuple[str, str], int] = defaultdict(int)

        def flush(key: tuple[str, str]) -> None:
            if not requests[key]:
                return
            provider, model = key
            self._submit(run, self.client_for(provider), JudgeBatchStage.APPLICABILITY, provider, model, requests[key])
            # Pending only: a failed submission has already closed its rows as errors.
            EvalResult.objects.filter(pk__in=request_pks[key], status=EvalResultStatus.PENDING).update(status=EvalResultStatus.IN_PROGRESS)
            requests[key] = []
            request_pks[key] = []
            request_bytes[key] = 0

        def flush_all() -> None:
            for key in list(requests):
                flush(key)

        for page in self._stub_pages(run, stubs):
            ungated_ids: list[int] = []
            inline: list[tuple[EvalResult, list[dict]]] = []
            for stub in page:
                # An eval declared as steps runs as a whole pair, synchronously: its steps can't be batched.
                if stub.eval_definition.dag:
                    from careerbench_runner.evals.tasks import run_eval_pair

                    EvalResult.objects.filter(pk=stub.pk).update(status=EvalResultStatus.IN_PROGRESS)
                    run_eval_pair.delay(str(stub.uuid))
                    continue
                if not (stub.eval_definition.applicability_body or "").strip():
                    ungated_ids.append(stub.pk)
                    continue
                gates = run_gate_slots(run, stub.eval_definition)
                # A gate of several votes is decided in one place once they are all in.
                if len(gates) > 1 or self.client_for(gates[0]["provider"]) is None:
                    inline.append((stub, gates))
                    continue
                text = texts.setdefault(stub.transcript_id, format_transcript(stub.transcript))
                key = (gates[0]["provider"], gates[0]["model_identifier"])
                requests[key].append(_gate_batch_request(stub, stub.eval_definition.applicability_body, text, gates[0]))
                request_pks[key].append(stub.pk)
                request_bytes[key] += requests[key][-1].size
                if len(requests[key]) >= MAX_REQUESTS_PER_BATCH or request_bytes[key] >= MAX_BYTES_PER_BATCH:
                    flush(key)
            self._gate_synchronously(inline)
            if ungated_ids:
                EvalResult.objects.filter(pk__in=ungated_ids).update(
                    status=EvalResultStatus.IN_PROGRESS,
                    applicable=True,
                    applicability_reasoning="No applicability gate; always applies.",
                )
            if _past(deadline):
                flush_all()
                if EvalResult.objects.filter(eval_run=run, status=EvalResultStatus.PENDING).exists():
                    return False
        flush_all()
        self._advance(run, deadline)
        return True

    def _stub_pages(
        self, run: EvalRun, stubs: Iterable[EvalResult] | None, page_size: int = 256
    ) -> Iterable[list[EvalResult]]:
        """Yield pending stubs in pages so a 159k run never materialises the whole set.

        Pending, not in-progress: a worker that dies mid-submit leaves the unsent
        rows pending, and a redelivery continues from there instead of resubmitting
        the chunks already handed to the provider.
        """
        if stubs is not None:
            rows = list(stubs)
            for i in range(0, len(rows), page_size):
                yield rows[i : i + page_size]
            return
        last_pk = 0
        qs = (
            EvalResult.objects.filter(eval_run=run, status=EvalResultStatus.PENDING)
            .select_related("transcript", "eval_definition")
            .prefetch_related("transcript__messages")
            .order_by("pk")
        )
        while True:
            page = list(qs.filter(pk__gt=last_pk)[:page_size])
            if not page:
                break
            yield page
            last_pk = page[-1].pk

    def _gate_synchronously(self, stubs: list[tuple[EvalResult, list[dict]]]) -> None:
        """One page's gates the Batch API can't take, ``SYNC_GATE_CONCURRENCY`` pairs at a time."""
        from asgiref.sync import async_to_sync

        if not stubs:
            return
        EvalResult.objects.filter(pk__in=[stub.pk for stub, _ in stubs]).update(status=EvalResultStatus.IN_PROGRESS)
        texts = [format_transcript(stub.transcript) for stub, _ in stubs]

        async def gate_all() -> list:
            limit = asyncio.Semaphore(SYNC_GATE_CONCURRENCY)

            async def gate(stub: EvalResult, gates: list[dict], text: str):
                async with limit:
                    return await run_gate(stub.eval_definition.applicability_body, text, gates)

            return await asyncio.gather(
                *(gate(stub, gates, text) for (stub, gates), text in zip(stubs, texts)), return_exceptions=True
            )

        for (stub, gates), outcome in zip(stubs, async_to_sync(gate_all)()):
            if isinstance(outcome, BaseException):
                self._applicability_failed(stub, f"Applicability error: {outcome}")
                continue
            verdict, gate_usage, gate_cost = outcome
            from careerbench_runner.evals.token_updates import stage_usage_updates

            usage = stage_usage_updates(gate_usage, "applicability", cost=gate_cost)
            self._record_applicability(stub, verdict, usage)

    # ── stage 2 ──────────────────────────────────────────────────────────────

    def start_judge_stage(self, run: EvalRun, deadline: float | None = None) -> None:
        """Materialise judge rows for every pair that passed the gate and submit them.

        Past ``deadline``, stops once a batch of the run is open: the rows not yet
        materialised stay awaiting judges, and the ``_advance`` after that batch is
        ingested continues from them.
        """
        from careerbench_runner.evals.services import EvalRunReconciler, materialize_judge_rows

        last_pk = 0
        qs = (
            EvalResult.objects.filter(
                eval_run=run, status=EvalResultStatus.IN_PROGRESS, applicable=True, error=False, judge_provider=""
            )
            .filter(eval_definition__dag__isnull=True)  # DAG pairs run whole, in run_eval_pair
            .select_related("transcript", "eval_definition")
            .prefetch_related("transcript__messages")
            .order_by("pk")
        )
        texts: dict[int, str] = {}
        pending: dict[tuple[str, str], list[BatchRequest]] = defaultdict(list)
        pending_bytes: dict[tuple[str, str], int] = defaultdict(int)  # running totals, as in start()
        submitted = False

        def flush() -> None:
            nonlocal submitted
            for (provider, model), chunk in pending.items():
                if not chunk:
                    continue
                self._submit(run, self.client_for(provider), JudgeBatchStage.JUDGE, provider, model, chunk)
                submitted = True
            pending.clear()
            pending_bytes.clear()

        while True:
            page = list(qs.filter(pk__gt=last_pk)[:256])
            if not page:
                break
            last_pk = page[-1].pk
            for stub in page:
                text = texts.setdefault(stub.transcript_id, format_transcript(stub.transcript))
                judges = slots_for(run, stub.eval_definition)
                for row in materialize_judge_rows(stub, judges, stub.applicability_reasoning):
                    client = self.client_for(row.judge_provider)
                    if client is None:
                        from careerbench_runner.evals.tasks import run_judge_row

                        run_judge_row.delay(str(row.uuid))
                        submitted = True
                        continue
                    key = (row.judge_provider, row.judge_model)
                    pending[key].append(_judge_batch_request(row, stub.eval_definition.judge_body, text, row.judge_model))
                    chunk = pending[key]
                    pending_bytes[key] += chunk[-1].size
                    if len(chunk) >= MAX_REQUESTS_PER_BATCH or pending_bytes[key] >= MAX_BYTES_PER_BATCH:
                        self._submit(run, client, JudgeBatchStage.JUDGE, row.judge_provider, row.judge_model, chunk)
                        pending[key] = []
                        pending_bytes[key] = 0
                        submitted = True
                        if _past(deadline):
                            flush()
                            if JudgeBatch.objects.filter(eval_run=run, status=JudgeBatchStatus.OPEN).exists():
                                return
        flush()
        if not submitted:
            EvalRunReconciler().reconcile_run(run)

    # ── submission ───────────────────────────────────────────────────────────

    def _submit(self, run: EvalRun, client: BaseBatchClient, stage: str, provider: str, model: str, requests: list[BatchRequest], attempt: int = 1) -> list[JudgeBatch]:
        batches = []
        for chunk in chunk_requests(requests):
            try:
                batch_id = client.submit(chunk)
            except Exception as exc:  # noqa: BLE001 - the rows are marked, the run goes on
                logger.exception("Batch submission failed for run %s (%s %s/%s)", run.uuid, stage, provider, model)
                batch = JudgeBatch.objects.create(
                    eval_run=run, provider=provider, model=model, stage=stage, attempt=attempt,
                    status=JudgeBatchStatus.FAILED, requests_total=len(chunk), error=str(exc)[:2000], ended_at=timezone.now(),
                )
                for request in chunk:
                    self._write_failure(batch, request.custom_id, BatchOutcome(request.custom_id, "errored", error=f"submission failed: {exc}"))
                batches.append(batch)
                continue
            batches.append(
                JudgeBatch.objects.create(
                    eval_run=run, provider=provider, model=model, stage=stage, attempt=attempt,
                    provider_batch_id=batch_id, status=JudgeBatchStatus.OPEN, requests_total=len(chunk), submitted_at=timezone.now(),
                )
            )
        return batches

    # ── polling ──────────────────────────────────────────────────────────────

    def poll(self) -> int:
        """Ingest every open batch the provider reports ended. Returns how many were ingested."""
        ingested = 0
        for batch in JudgeBatch.objects.filter(status=JudgeBatchStatus.OPEN).select_related("eval_run"):
            client = self.client_for(batch.provider)
            if client is None:
                continue
            try:
                status = client.status(batch.provider_batch_id)
            except Exception:  # noqa: BLE001 - try again next tick
                logger.exception("Could not poll batch %s", batch.provider_batch_id)
                continue
            if not status.ended:
                continue
            if self.ingest(batch, client):
                ingested += 1
        return ingested

    def ingest(self, batch: JudgeBatch, client: BaseBatchClient) -> bool:
        """Write an ended batch's results; False when another poll has it or already ingested it.

        Polls overlap once one of them runs a long judge-stage slice, and the
        batch list a poll iterates goes stale meanwhile: the row lock keeps two
        of them from writing (and paying for, and resubmitting) the same batch.
        """
        run = batch.eval_run
        counts = defaultdict(int)
        retry: list[str] = []
        usage_per_eval: dict[int, LLMUsage] = defaultdict(LLMUsage)
        with transaction.atomic():
            claimed = JudgeBatch.objects.select_for_update(skip_locked=True).filter(pk=batch.pk, status=JudgeBatchStatus.OPEN).first()
            if claimed is None:
                return False
            for outcome in client.results(batch.provider_batch_id):
                counts[outcome.kind] += 1
                if outcome.kind == "succeeded":
                    eval_definition_id = self._write_success(batch, outcome)
                    if eval_definition_id is not None:
                        usage_per_eval[eval_definition_id] += usage_from_batch_dict(outcome.usage)
                elif outcome.retryable and batch.attempt == 1:
                    retry.append(outcome.custom_id)
                else:
                    self._write_failure(batch, outcome.custom_id, outcome)
            JudgeBatch.objects.filter(pk=batch.pk).update(
                status=JudgeBatchStatus.ENDED, ended_at=timezone.now(),
                requests_succeeded=counts["succeeded"], requests_errored=counts["errored"],
                requests_expired=counts["expired"], requests_canceled=counts["canceled"],
            )
        log_prompt_cache_usage(batch, usage_per_eval)
        if retry:
            self._resubmit(batch, client, retry)
        self._advance(run, submit_deadline())
        return True

    def _resubmit(self, batch: JudgeBatch, client: BaseBatchClient, custom_ids: list[str]) -> None:
        from careerbench_runner.evals.services import run_gate_slots

        rows = (
            EvalResult.objects.filter(uuid__in=[row_uuid(c) for c in custom_ids])
            .select_related("transcript", "eval_definition")
            .order_by("pk")
        )
        requests = []
        for row in rows:
            text = format_transcript(row.transcript)
            if batch.stage == JudgeBatchStage.APPLICABILITY:
                gate = run_gate_slots(batch.eval_run, row.eval_definition)[0]
                requests.append(_gate_batch_request(row, row.eval_definition.applicability_body, text, gate))
            else:
                requests.append(_judge_batch_request(row, row.eval_definition.judge_body, text, batch.model))
        logger.info("Resubmitting %d %s requests of run %s", len(requests), batch.stage, batch.eval_run_id)
        self._submit(batch.eval_run, client, batch.stage, batch.provider, batch.model, requests, attempt=batch.attempt + 1)

    def _advance(self, run: EvalRun, deadline: float | None = None) -> None:
        """When no batch of the run is open: applicability done → judge stage; judging done → settle."""
        from careerbench_runner.evals.services import EvalRunReconciler

        if JudgeBatch.objects.filter(eval_run=run, status=JudgeBatchStatus.OPEN).exists():
            return
        # Stubs still pending belong to a start_eval_run that has not finished
        # submitting; its last slice advances the run. Judging now would pick up
        # rows whose applicability batch is still out.
        if EvalResult.objects.filter(eval_run=run, status=EvalResultStatus.PENDING).exists():
            return
        awaiting_judges = EvalResult.objects.filter(
            eval_run=run, status=EvalResultStatus.IN_PROGRESS, applicable=True, error=False, judge_provider="",
            eval_definition__dag__isnull=True,
        ).exists()
        if awaiting_judges:
            self.start_judge_stage(run, deadline)
        else:
            EvalRunReconciler().reconcile_run(run)

    # ── writing rows ─────────────────────────────────────────────────────────

    def _usage_fields(self, outcome: BatchOutcome, model: str, stage: str) -> dict:
        from careerbench_runner.evals.token_updates import batch_stage_usage_updates

        stage_key = "applicability" if stage == JudgeBatchStage.APPLICABILITY else "judge"
        return batch_stage_usage_updates(outcome.usage, model, stage_key)

    def _write_success(self, batch: JudgeBatch, outcome: BatchOutcome) -> int | None:
        """Record a succeeded request on its row; returns the row's eval definition id (None for an unknown row)."""
        row = EvalResult.objects.select_related("eval_run").filter(uuid=row_uuid(outcome.custom_id)).first()
        if row is None:
            logger.warning("Batch %s returned an unknown custom_id %s", batch.provider_batch_id, outcome.custom_id)
            return None
        self._write_verdict(batch, row, outcome)
        return row.eval_definition_id

    def _write_verdict(self, batch: JudgeBatch, row: EvalResult, outcome: BatchOutcome) -> None:
        usage = self._usage_fields(outcome, batch.model, batch.stage)
        if batch.stage == JudgeBatchStage.APPLICABILITY:
            try:
                verdict = ApplicabilityVerdict.model_validate(outcome.data)
            except ValidationError as exc:
                self._applicability_failed(row, f"Applicability output failed validation: {exc.errors()[0]['msg']}", usage)
                return
            self._record_applicability(row, verdict, usage)
            return
        try:
            verdict = JudgeVerdict.model_validate(outcome.data)
        except ValidationError as exc:
            EvalResult.objects.filter(pk=row.pk).update(
                status=EvalResultStatus.COMPLETED, passed=None, error=True,
                reasoning=f"Judge output failed validation: {exc.errors()[0]['msg']}", completed_at=timezone.now(), **usage,
            )
            return
        EvalResult.objects.filter(pk=row.pk).update(
            status=EvalResultStatus.COMPLETED, passed=verdict.passed, error=False,
            reasoning=verdict.reasoning.strip(), completed_at=timezone.now(), **usage,
        )

    def _record_applicability(self, row: EvalResult, verdict: ApplicabilityVerdict, usage: dict | None = None) -> None:
        usage = usage or {}
        if verdict.applicable:
            EvalResult.objects.filter(pk=row.pk).update(applicable=True, applicability_reasoning=verdict.reasoning.strip(), **usage)
        else:
            EvalResult.objects.filter(pk=row.pk).update(
                applicable=False, applicability_reasoning=verdict.reasoning.strip(), judge_provider="", judge_model="",
                status=EvalResultStatus.COMPLETED, passed=None, error=False, completed_at=timezone.now(), **usage,
            )

    def _applicability_failed(self, row: EvalResult, reason: str, usage: dict | None = None) -> None:
        judges = slots_for(row.eval_run, row.eval_definition) or [{}]
        EvalResult.objects.filter(pk=row.pk).update(
            applicable=True, applicability_reasoning=reason,
            judge_provider=judges[0].get("provider", ""), judge_model=judges[0].get("model_identifier", ""),
            status=EvalResultStatus.COMPLETED, passed=None, error=True, reasoning="Applicability gate failed",
            completed_at=timezone.now(), **(usage or {}),
        )

    def _write_failure(self, batch: JudgeBatch, custom: str, outcome: BatchOutcome) -> None:
        row = EvalResult.objects.select_related("eval_run").filter(uuid=row_uuid(custom)).first()
        if row is None:
            return
        if batch.stage == JudgeBatchStage.APPLICABILITY:
            self._applicability_failed(row, f"Applicability batch {outcome.kind}: {outcome.error}")
            return
        EvalResult.objects.filter(pk=row.pk).update(
            status=EvalResultStatus.COMPLETED, passed=None, error=True,
            reasoning=f"Judge batch {outcome.kind}: {outcome.error}", completed_at=timezone.now(),
        )

    # ── cancel ───────────────────────────────────────────────────────────────

    def cancel(self, run: EvalRun) -> int:
        """Cancel the run's open batches at the provider; returns how many were canceled."""
        canceled = 0
        for batch in JudgeBatch.objects.filter(eval_run=run, status=JudgeBatchStatus.OPEN):
            client = self.client_for(batch.provider)
            try:
                if client is not None:
                    client.cancel(batch.provider_batch_id)
            except Exception:  # noqa: BLE001 - the rows are canceled regardless
                logger.exception("Could not cancel batch %s", batch.provider_batch_id)
            JudgeBatch.objects.filter(pk=batch.pk).update(status=JudgeBatchStatus.CANCELED, ended_at=timezone.now())
            canceled += 1
        return canceled
