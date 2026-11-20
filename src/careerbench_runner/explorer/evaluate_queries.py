"""Read models for the Evaluate a dataset page: dataset tiles, judge slots, the cost review and recent runs.

Kept out of ``queries.py``, which is already very long.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from django.db.models import Count, Q
from django.utils import timezone

from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.evals.judges import (
    JUDGE_SOURCE_CONFIGURED,
    JUDGE_SOURCE_OVERRIDE,
    eval_judge_slots,
)
from careerbench_runner.explorer.cost_estimate import (
    estimate_eval_run,
    eval_run_estimate_text,
    format_usd,
    judging_caveats,
)
from careerbench_runner.explorer.queries import (
    CostLine,
    CostReview,
    _StatusBadgeMixin,
    applicability_cost_line,
    judges_cost_line,
    list_job_summaries,
)
from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, JudgeMode
from careerbench_runner.jobs.models import EvalRun

RECENT_DATASET_LIMIT = 8
RECENT_RUN_LIMIT = 4


@dataclass
class DatasetTile:
    uuid: uuid.UUID
    name: str
    target_name: str
    meta: str
    conversations: int
    status_text: str
    disabled: bool


def list_dataset_tiles() -> list[DatasetTile]:
    """Recent datasets; one still generating, or with no finished conversation, can't be evaluated yet."""
    tiles = []
    for job in list_job_summaries(limit=RECENT_DATASET_LIMIT):
        if job.is_active:
            status_text = "Still generating"
            disabled = True
        elif job.transcripts_completed == 0:
            status_text = "No finished conversations"
            disabled = True
        else:
            status_text = "Ready"
            disabled = False
        tiles.append(
            DatasetTile(
                uuid=job.uuid,
                name=job.name,
                target_name=job.target_name,
                meta=job.recent_meta,
                conversations=job.transcripts_completed,
                status_text=status_text,
                disabled=disabled,
            )
        )
    return tiles


def judge_slot_counts(evals: list[EvalDefinition], panel: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Per eval uuid, the judge calls per pair under configured judges (an override always makes one)."""
    counts = {}
    for eval_definition in evals:
        configured_slots = eval_judge_slots(eval_definition, JUDGE_SOURCE_CONFIGURED, panel)
        counts[str(eval_definition.uuid)] = {"slots": len(configured_slots)}
    return counts


BATCH_MODE_TEXT = (
    "Batch API (recommended): every applicability check and judge call goes through the providers' "
    "Batch APIs at half the price of sync. Results usually arrive within an hour, and at most a day."
)
SYNC_MODE_TEXT = "Sync: every call runs right away, at full price: twice what the Batch API costs."
SYNC_WARNING = "Sync costs twice as much as the Batch API. Only choose it when you need the results right away."


def build_eval_run_cost_review(
    job_name: str,
    conversations: int,
    evals: list[EvalDefinition],
    judge_source: str,
    panel: list[dict[str, Any]],
    transcript_tokens: int,
    judge_mode: str = JudgeMode.BATCH,
) -> CostReview:
    """The calls an evaluation run will make, by model and the account they bill.

    ``panel`` is the override judges, or JUDGE_PANEL for configured runs (it scores evals without a judge_config).
    ``transcript_tokens`` is the dataset's measured average transcript size (``measure_transcript_tokens``).
    """
    eval_count = len(evals)
    pairs = conversations * eval_count
    gated = any(eval_definition.applicability_body.strip() for eval_definition in evals)

    lines = [
        CostLine(
            "Size",
            f"{conversations} finished conversation{'s' if conversations != 1 else ''} × "
            f"{eval_count} eval{'s' if eval_count != 1 else ''} = {pairs} pairs.",
        )
    ]
    if gated:
        lines.append(applicability_cost_line(conversations, evals, judge_source))
    lines.append(judges_cost_line(conversations, evals, judge_source, panel))
    batch = judge_mode == JudgeMode.BATCH
    lines.append(CostLine("Judge mode", BATCH_MODE_TEXT if batch else SYNC_MODE_TEXT))
    estimate = estimate_eval_run(conversations, evals, judge_source, panel, batch, transcript_tokens)
    other = estimate_eval_run(conversations, evals, judge_source, panel, not batch, transcript_tokens)
    if estimate.is_priced and estimate.total_usd > 0:
        batch_usd, sync_usd = (estimate, other) if batch else (other, estimate)
        lines.append(
            CostLine(
                "Batch vs sync",
                f"About {format_usd(batch_usd.total_usd)} through the Batch API, "
                f"about {format_usd(sync_usd.total_usd)} sync.",
            )
        )
    estimate_text = eval_run_estimate_text(estimate) + " Your providers' consoles will show what you've actually been billed."
    caveats = judging_caveats(estimate) if estimate.is_priced else []
    lines.insert(0, CostLine("Estimated cost", estimate_text, notes=caveats))

    warnings = []
    if not batch:
        warnings.append(SYNC_WARNING)
    if judge_source == JUDGE_SOURCE_OVERRIDE:
        warnings.append(
            "Validation stats only describe each criterion's configured judge. Results from an override aren't covered by them."
        )
    intro = f"{job_name}: {conversations} conversation{'s' if conversations != 1 else ''} scored against {eval_count} eval{'s' if eval_count != 1 else ''}."
    return CostReview(
        conversations=conversations, target_name=job_name, lines=lines, warnings=warnings, intro=intro
    )


@dataclass
class RecentEvalRun(_StatusBadgeMixin):
    uuid: uuid.UUID
    name: str
    status: str
    date: object
    eval_count: int
    results_total: int
    results_done: int

    @property
    def is_active(self) -> bool:
        return self.status in (JobStatus.PENDING, JobStatus.IN_PROGRESS)

    @property
    def progress_pct(self) -> int:
        if not self.results_total:
            return 0
        return round(self.results_done / self.results_total * 100)

    @property
    def recent_meta(self) -> str:
        """"24 evals · 7,120 of 12,000 judgements done" while running, else "24 evals · 12,000 judgements · Oct 31"."""
        evals = f"{self.eval_count} {'criteria' if self.eval_count != 1 else 'criterion'}"
        if self.is_active:
            return f"{evals} · {self.results_done:,} of {self.results_total:,} judgements done"
        created = timezone.localtime(self.date)
        return f"{evals} · {self.results_total:,} judgements · {created:%b} {created.day}"


def list_recent_eval_runs(limit: int = RECENT_RUN_LIMIT) -> list[RecentEvalRun]:
    finished = Q(results__status__in=[EvalResultStatus.COMPLETED, EvalResultStatus.FAILED])
    runs = EvalRun.objects.annotate(
        n_evals=Count("results__eval_definition", distinct=True),
        n_results=Count("results"),
        n_done=Count("results", filter=finished),
    ).order_by("-created_at")[:limit]
    recent = []
    for run in runs:
        recent.append(
            RecentEvalRun(
                uuid=run.uuid,
                name=run.name or str(run.uuid)[:8],
                status=run.status,
                date=run.created_at,
                eval_count=run.n_evals,
                results_total=run.n_results,
                results_done=run.n_done,
            )
        )
    return recent
