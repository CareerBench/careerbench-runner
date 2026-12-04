"""The evaluation run overview: what was run, what it cost, and per-eval / per-conversation tables.

Grading dollars are derived from EvalResult stage tokens (see ``pricing_display``); the CSV
export carries the same tokens and derived dollars as the pilot reports under ``reports/``.
"""
from __future__ import annotations

import csv
import io
import uuid
from dataclasses import dataclass, field

from django.db.models import Count, Q, Sum

from careerbench_runner.content import labels as content_labels
from careerbench_runner.content.models import ContentSnapshot, EvalDefinition
from careerbench_runner.evals.judges import JUDGE_SOURCE_CONFIGURED
from careerbench_runner.evals.reporting import BucketCounts, pair_buckets
from careerbench_runner.explorer.bench_queries import eval_confidence, first_label, normalized_labels
from careerbench_runner.explorer.cost_estimate import format_reported_usd
from careerbench_runner.explorer.pricing_display import GradingCost, format_precise_usd, grading_costs
from careerbench_runner.explorer.queries import (
    ErrorSummary,
    RunSummary,
    _pct,
    _rate_colors,
    build_error_summary,
    build_run_summary,
    content_snapshot_at,
)
from careerbench_runner.jobs.enums import JudgeMode
from careerbench_runner.jobs.models import EvalRun, Transcript

OVERVIEW_TABS = ("evals", "conversations")


@dataclass
class OverviewRow:
    """Pass counts and derived grading spend for one eval, or one conversation, of a run."""

    buckets: BucketCounts
    grading: GradingCost

    @property
    def pass_pct(self) -> int | None:
        return _pct(self.buckets.pass_rate)

    @property
    def pass_bar_color(self) -> str:
        return _rate_colors(self.buckets.pass_rate)[0]

    @property
    def applied(self) -> int:
        """Finished pairs whose gate let the eval through (errors included: they were attempted)."""
        finished = self.buckets.tasks_total - self.buckets.tasks_pending
        return finished - self.buckets.not_applicable

    @property
    def gate_label(self) -> str:
        return format_precise_usd(self.grading.gate_usd)

    @property
    def judges_label(self) -> str:
        return format_precise_usd(self.grading.judges_usd)

    @property
    def total_label(self) -> str:
        return format_precise_usd(self.grading.total_usd)


@dataclass
class EvalOverviewRow(OverviewRow):
    content_id: uuid.UUID | None = None
    slug: str = ""
    name: str = ""
    skill_area: str = ""
    confidence_label: str = ""
    gated: bool = False
    judges_per_eval: int = 1

    @property
    def judges_note(self) -> str:
        if self.judges_per_eval == 1:
            return "1 judge"
        return f"panel of {self.judges_per_eval}"


@dataclass
class ConversationOverviewRow(OverviewRow):
    transcript_uuid: uuid.UUID | None = None
    persona_label: str = ""
    goal_label: str = ""


@dataclass
class RunOverview:
    summary: RunSummary
    content_snapshot: ContentSnapshot | None
    dataset_conversation_count: int
    dataset_learner_usd: float
    dataset_coach_usd: float
    dataset_coach_unknown: int
    dataset_learner_unknown: int = 0
    # Conversations missing either side's cost, for the combined total.
    dataset_cost_unknown: int = 0
    error_summary: ErrorSummary = field(default_factory=lambda: ErrorSummary(count=0))

    @property
    def content_branch(self) -> str:
        """The content branch the run used; "" when unknown or a detached checkout."""
        if self.content_snapshot is None:
            return ""
        branch = self.content_snapshot.branch
        if branch == "HEAD":
            return ""
        return branch

    @property
    def content_commit(self) -> str:
        if self.content_snapshot is None:
            return ""
        return self.content_snapshot.commit[:7]

    @property
    def dataset_total_label(self) -> str:
        return format_reported_usd(self.dataset_learner_usd + self.dataset_coach_usd, self.dataset_cost_unknown)

    @property
    def dataset_learner_label(self) -> str:
        return format_reported_usd(self.dataset_learner_usd, self.dataset_learner_unknown)

    @property
    def dataset_coach_label(self) -> str:
        return format_reported_usd(self.dataset_coach_usd, self.dataset_coach_unknown)


def judges_per_eval(run: EvalRun, content_id: uuid.UUID | None) -> int:
    """How many judges voted on each conversation for this eval (its own panel, else the run's)."""
    if run.judge_source == JUDGE_SOURCE_CONFIGURED:
        configured = (run.eval_judges or {}).get(str(content_id))
        if configured:
            return len(configured)
    panel = run.judges or []
    return max(1, len(panel))


def eval_labels(eval_definition: EvalDefinition | None) -> tuple[str, str]:
    """(skill area, confidence) as the bench pages word them; empty strings when unlabelled."""
    if eval_definition is None:
        return "", ""
    labels = normalized_labels(eval_definition.labels or {})
    skill_area = first_label(labels, "skill_area")
    skill_label = content_labels.humanize_value("skill_area", skill_area) if skill_area else ""
    confidence = eval_confidence(eval_definition)
    confidence_label = content_labels.humanize_value("confidence", confidence) if confidence else ""
    return skill_label, confidence_label


def build_eval_rows(run: EvalRun) -> list[EvalOverviewRow]:
    """One row per eval, lowest pass rate first (unrated evals last)."""
    grouped = pair_buckets(run.results.all(), ("eval_definition__content_id",))
    costs = grading_costs(run, group_by="eval_definition__content_id")
    content_ids = []
    for (content_id,) in grouped:
        content_ids.append(content_id)
    definitions = {}
    for eval_definition in EvalDefinition.objects.filter(content_id__in=content_ids):
        definitions[eval_definition.content_id] = eval_definition

    rows = []
    for (content_id,), buckets in grouped.items():
        eval_definition = definitions.get(content_id)
        skill_area, confidence_label = eval_labels(eval_definition)
        gated = eval_definition is not None and bool(eval_definition.applicability_body.strip())
        rows.append(
            EvalOverviewRow(
                buckets=buckets,
                grading=costs.get(content_id, GradingCost(costs_incomplete=run.costs_incomplete)),
                content_id=content_id,
                slug=eval_definition.slug if eval_definition else "?",
                name=eval_definition.name if eval_definition else "?",
                skill_area=skill_area,
                confidence_label=confidence_label,
                gated=gated,
                judges_per_eval=judges_per_eval(run, content_id),
            )
        )
    rows.sort(key=pass_rate_sort_key)
    return rows


def pass_rate_sort_key(row: OverviewRow) -> tuple[bool, float, str]:
    rate = row.buckets.pass_rate
    name = getattr(row, "name", "") or getattr(row, "persona_label", "")
    return (rate is None, rate or 0.0, name.lower())


def build_conversation_rows(run: EvalRun) -> list[ConversationOverviewRow]:
    """One row per judged conversation, lowest pass rate first."""
    grouped = pair_buckets(run.results.all(), ("transcript_id",))
    costs = grading_costs(run, group_by="transcript_id")
    transcript_ids = []
    for (transcript_id,) in grouped:
        transcript_ids.append(transcript_id)
    transcripts = Transcript.objects.filter(pk__in=transcript_ids).select_related("persona", "goal")

    rows = []
    for transcript in transcripts:
        buckets = grouped.get((transcript.pk,), BucketCounts())
        persona_label = transcript.persona.slug or str(transcript.persona.uuid)[:8]
        goal_label = "(no goal)"
        if transcript.goal:
            goal_label = transcript.goal.name or transcript.goal.slug
        rows.append(
            ConversationOverviewRow(
                buckets=buckets,
                grading=costs.get(transcript.pk, GradingCost(costs_incomplete=run.costs_incomplete)),
                transcript_uuid=transcript.uuid,
                persona_label=persona_label,
                goal_label=goal_label,
            )
        )
    rows.sort(key=pass_rate_sort_key)
    return rows


def build_run_overview(run: EvalRun) -> RunOverview:
    """The run page above its tabs: what was run, what it cost, and the headline metrics."""
    summary = build_run_summary(run, with_extremes=False)
    generation = run.synthetic_job.transcripts.aggregate(
        conversations=Count("id"),
        learner=Sum("persona_total_cost"),
        coach=Sum("total_cost"),
        coach_unknown=Count("id", filter=Q(total_cost__isnull=True)),
        learner_unknown=Count("id", filter=Q(persona_total_cost__isnull=True)),
        cost_unknown=Count("id", filter=Q(total_cost__isnull=True) | Q(persona_total_cost__isnull=True)),
    )
    return RunOverview(
        summary=summary,
        content_snapshot=content_snapshot_at(run.created_at),
        dataset_conversation_count=generation["conversations"],
        dataset_learner_usd=float(generation["learner"] or 0.0),
        dataset_coach_usd=float(generation["coach"] or 0.0),
        dataset_coach_unknown=generation["coach_unknown"],
        dataset_learner_unknown=generation["learner_unknown"],
        dataset_cost_unknown=generation["cost_unknown"],
        error_summary=build_error_summary(run),
    )


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------

CSV_COUNT_COLUMNS = ["pairs", "applied", "passed", "failed", "not_applicable", "errors", "pass_rate"]
CSV_TOKEN_COLUMNS = [
    "gate_checks",
    "gate_input_tokens",
    "gate_cached_tokens",
    "gate_output_tokens",
    "gate_reasoning_tokens",
    "judge_calls",
    "judge_input_tokens",
    "judge_cached_tokens",
    "judge_output_tokens",
    "judge_reasoning_tokens",
    "gate_cost_usd",
    "judge_cost_usd",
    "total_cost_usd",
]


def csv_counts_and_tokens(row: OverviewRow) -> list:
    buckets = row.buckets
    pass_rate = "" if buckets.pass_rate is None else round(buckets.pass_rate, 4)
    grading = row.grading
    return [
        buckets.tasks_total,
        row.applied,
        buckets.passed,
        buckets.failed,
        buckets.not_applicable,
        buckets.errors,
        pass_rate,
        grading.gate_checks,
        grading.gate_prompt_tokens,
        grading.gate_cached_tokens,
        grading.gate_completion_tokens,
        grading.gate_reasoning_tokens,
        grading.judge_calls,
        grading.judge_prompt_tokens,
        grading.judge_cached_tokens,
        grading.judge_completion_tokens,
        grading.judge_reasoning_tokens,
        round(grading.gate_usd, 6),
        round(grading.judges_usd, 6),
        round(grading.total_usd, 6),
    ]


def run_csv(run: EvalRun, by: str) -> str:
    """The run's per-eval (``by="eval"``) or per-conversation (``by="conversation"``) CSV.

    Dollars are derived from the recorded tokens at today's prices, times the batch discount
    for a batch run; input tokens exclude cache reads, which are their own column.
    ``costs_incomplete`` is "yes" for a run started before gate and judge usage were recorded
    apart, whose dollars undercount.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    batch = "yes" if run.judge_mode == JudgeMode.BATCH else "no"
    costs_incomplete = "yes" if run.costs_incomplete else "no"
    if by == "conversation":
        writer.writerow(
            ["transcript_uuid", "persona", "goal", "batch", "costs_incomplete", *CSV_COUNT_COLUMNS, *CSV_TOKEN_COLUMNS]
        )
        for row in build_conversation_rows(run):
            writer.writerow(
                [row.transcript_uuid, row.persona_label, row.goal_label, batch, costs_incomplete, *csv_counts_and_tokens(row)]
            )
        return buffer.getvalue()

    writer.writerow(
        [
            "eval_slug", "eval_name", "eval_id", "gated", "judges_per_eval", "batch", "costs_incomplete",
            *CSV_COUNT_COLUMNS, *CSV_TOKEN_COLUMNS,
        ]
    )
    for row in build_eval_rows(run):
        gated = "yes" if row.gated else "no"
        writer.writerow(
            [
                row.slug, row.name, row.content_id, gated, row.judges_per_eval, batch, costs_incomplete,
                *csv_counts_and_tokens(row),
            ]
        )
    return buffer.getvalue()
