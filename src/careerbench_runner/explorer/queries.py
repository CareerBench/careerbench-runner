"""View-model builders for the Synthetic Eval Explorer.

These functions translate the EvalRun / Transcript / EvalResult schema into the
shapes the mockup expects (runs list, persona x goal grid, evals list, eval
definition drilldown, and conversation view). Aggregation semantics match
``evals.reporting`` so numbers line up with ``just eval-report``.
"""
from __future__ import annotations

import json
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, Max, Q, Sum
from django.utils import timezone

from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, JudgeMode, TranscriptStatus
from careerbench_runner.llm.config import (
    persona_llm_or_default,
    persona_snapshot_from_override,
    persona_snapshot_from_settings,
)
from careerbench_runner.content.models import ContentSnapshot, EvalDefinition
from careerbench_runner.evals.judges import (
    JUDGE_SOURCE_CONFIGURED,
    JUDGE_SOURCE_OVERRIDE,
    describe_slots,
    eval_gate_slots,
    eval_judge_slots,
    gate_slot,
    has_own_gate,
)
from careerbench_runner.evals.reporting import (
    BucketCounts,
    overall_buckets,
    pair_buckets,
    pair_verdict,
    run_gates_label,
    run_judges_label,
)
from careerbench_runner.explorer.cost_estimate import (
    EvalRunEstimate,
    estimate_eval_run,
    estimate_persona,
    format_reported_usd,
    format_usd,
    guess_transcript_tokens,
    judging_amount_text,
    judging_caveats,
    measure_transcript_tokens,
    persona_caching_caveat,
    unpriced_text,
)
from careerbench_runner.explorer.message_display import TurnSegment, parse_turn_segments
from careerbench_runner.explorer.pricing_display import (
    GradingCost,
    format_precise_usd,
    gate_model_for,
    grading_costs,
    run_grading_cost,
)
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.registry import registry
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript



# Cell/badge coloring: the theme's fail and pass dot colors, with an explicit
# 50% stop because a straight red→green blend passes through brown. Grid cells
# fade through a light neutral (their text color adapts); rates drawn as text
# or bars on white go through amber so a 50% stays legible.
_PALETTE = {
    "pass": (46, 154, 98),
    "mid_cell": (228, 222, 206),
    "mid_rate": (176, 120, 30),
    "fail": (201, 74, 58),
    "na": (195, 201, 196),
}


def _lerp(a: tuple, b: tuple, t: float) -> tuple[int, int, int]:
    return (
        round(a[0] + (b[0] - a[0]) * t),
        round(a[1] + (b[1] - a[1]) * t),
        round(a[2] + (b[2] - a[2]) * t),
    )


def _rate_rgb(rate: float, midpoint: tuple[int, int, int]) -> tuple[int, int, int]:
    if rate < 0.5:
        return _lerp(_PALETTE["fail"], midpoint, rate * 2)
    return _lerp(midpoint, _PALETTE["pass"], (rate - 0.5) * 2)


def _fg_for(rgb: tuple[int, int, int]) -> str:
    lum = (rgb[0] * 299 + rgb[1] * 587 + rgb[2] * 114) / 1000
    return "#1F2A2E" if lum > 150 else "#ffffff"


def _rgb_css(rgb: tuple[int, int, int]) -> str:
    return f"rgb({rgb[0]},{rgb[1]},{rgb[2]})"


def _rate_colors(rate: float | None) -> tuple[str, str]:
    """Solid badge color for a 0..1 pass rate (red -> green)."""
    if rate is None:
        return "var(--line)", "var(--ink-2)"
    rgb = _rate_rgb(rate, _PALETTE["mid_rate"])
    return _rgb_css(rgb), _fg_for(rgb)


def _cell_colors(passed: int, failed: int, na: int) -> tuple[str, str]:
    app = passed + failed
    tot = passed + failed + na
    if tot == 0:
        return "var(--canvas)", "var(--subtle)"
    pf = (passed / app) if app else 0.0
    base = _rate_rgb(pf, _PALETTE["mid_cell"])
    na_frac = (na / tot) if tot else 0.0
    # Light N/A wash only — heavy dimming made the matrix look dead.
    base = _lerp(base, _PALETTE["na"], na_frac * 0.32)
    return _rgb_css(base), _fg_for(base)


def _pct(rate: float | None) -> int | None:
    """0..1 rate -> integer percent, or None."""
    if rate is None:
        return None
    return round(rate * 100)


def _format_duration(run: EvalRun | SyntheticJob) -> str | None:
    if not run.completed_at or not run.created_at:
        return None
    seconds = int((run.completed_at - run.created_at).total_seconds())
    if seconds < 0:
        return None
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {secs}s"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h {mins}m"


def _job_advisor_label(job: SyntheticJob) -> str:
    """The target's name, or what its interface calls the job's options (a pinned model, say)."""
    target = getattr(job, "target", None)
    options = getattr(job, "target_options", None) or {}
    if target is not None and options and target.interface in registry:
        label = registry.get(target.interface).describe_target_options(options)
        if label:
            return label
    return target.name if target is not None else "Advisor"


def _job_target_interface(job: SyntheticJob) -> str:
    """The advisor target's interface key (echo or openrouter, say); empty without a target."""
    target = getattr(job, "target", None)
    return target.interface if target is not None else ""


def _job_system_label(job: SyntheticJob) -> str:
    target = getattr(job, "target", None)
    base = (target.url if target else "").rstrip("/")
    host = base.split("://", 1)[-1] if "://" in base else base
    if target is not None:
        return f"{target.name} · {host}" if host else target.name
    return host or "Advisor"


def _advisor_label(run: EvalRun) -> str:
    return _job_advisor_label(run.synthetic_job)


def _target_interface(run: EvalRun) -> str:
    return _job_target_interface(run.synthetic_job)


def _system_label(run: EvalRun) -> str:
    return _job_system_label(run.synthetic_job)


def target_detail_label(target: Target | None) -> str:
    """"OpenRouter · google/gemini-2.5-flash", or the interface and URL host when there's no model."""
    if target is None:
        return ""
    interface_label = target.interface
    if target.interface in registry:
        interface_label = registry.get(target.interface).display_name
    model = describe_target(target).get("model", "")
    if model:
        return f"{interface_label} · {model}"
    base = (target.url or "").rstrip("/")
    host = base.split("://", 1)[-1] if "://" in base else base
    if host:
        return f"{interface_label} · {host}"
    return interface_label


def persona_model_label(job: SyntheticJob) -> str:
    persona_llm = persona_llm_or_default(job.persona_llm)
    return persona_llm.get("model_identifier", "") or "—"


def persona_model_detail(job: SyntheticJob) -> str:
    """"Anthropic · no thinking": which account the learner bills and how hard it thinks."""
    persona_llm = persona_llm_or_default(job.persona_llm)
    account = account_name(persona_llm.get("provider", ""))
    effort = persona_llm.get("effort") or "none"
    if effort == "none":
        return f"{account} · no thinking"
    return f"{account} · thinking at {effort} effort"


def judges_summary(run: EvalRun) -> str:
    """Who judged the run, e.g. "Configured per eval" or "Override · claude-sonnet-4-6"."""
    if run.judge_source == JUDGE_SOURCE_CONFIGURED and run.eval_judges:
        return "Configured per eval"

    panel = run.judges or []
    models = []
    for judge in panel:
        model = judge.get("model_identifier", "?")
        if model not in models:
            models.append(model)
    prefix = "Override" if run.judge_source == JUDGE_SOURCE_OVERRIDE else "Default panel"
    if len(models) == 1:
        return f"{prefix} · {models[0]}"
    return f"{prefix} · {len(panel)} judges"


def gates_summary(run: EvalRun) -> str:
    """The applicability gate's model, or "Configured per eval" when each eval brings its own."""
    if run.gate_slots:
        return "Configured per eval"
    return run.applicability_model or "—"


def content_snapshot_at(moment) -> ContentSnapshot | None:
    """The content snapshot that was loaded at ``moment``, or None when none was."""
    return ContentSnapshot.objects.filter(loaded_at__lte=moment).order_by("-loaded_at", "-id").first()


def content_version_at(moment) -> str:
    """The content snapshot that was loaded at ``moment`` (``branch @ sha``), or "" when none was."""
    snapshot = content_snapshot_at(moment)
    if snapshot is None:
        return ""
    return snapshot.version_label


def run_pass_pct(run: EvalRun) -> int | None:
    return _pct(overall_buckets(run.results.all()).pass_rate)


def best_pass_pct_for_job(job: SyntheticJob) -> int | None:
    """The highest pass rate among the job's completed eval runs."""
    best = None
    for run in job.eval_runs.filter(status=JobStatus.COMPLETED):
        pct = run_pass_pct(run)
        if pct is None:
            continue
        if best is None or pct > best:
            best = pct
    return best


def transcript_pass_pcts(run: EvalRun, transcript_ids: list[int]) -> dict[int, int | None]:
    """Each transcript's pass rate in ``run``, keyed by transcript pk (absent when never judged)."""
    results = run.results.filter(transcript_id__in=transcript_ids)
    rates: dict[int, int | None] = {}
    for (transcript_id,), buckets in pair_buckets(results, ("transcript_id",)).items():
        rates[transcript_id] = _pct(buckets.pass_rate)
    return rates


# ---------------------------------------------------------------------------
# Runs list + run detail
# ---------------------------------------------------------------------------


@dataclass
class EvalStat:
    content_id: uuid.UUID | None
    slug: str
    name: str
    buckets: BucketCounts
    is_dag: bool = False  # declared as steps: the run has a step grid for it

    @property
    def pass_pct(self) -> int | None:
        return _pct(self.buckets.pass_rate)

    @property
    def appl_pct(self) -> int | None:
        return _pct(self.buckets.applicability_rate)

    @property
    def pass_bg(self) -> str:
        return _rate_colors(self.buckets.pass_rate)[0]

    @property
    def pass_fg(self) -> str:
        return _rate_colors(self.buckets.pass_rate)[1]


@dataclass
class PipelineStage:
    stage: str
    model: str
    note: str = ""
    params: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class DetMetric:
    """One deterministic / engineering metric row or chip."""

    key: str
    name: str
    kind: str  # ratio | scalar
    description: str
    display: str = "—"
    unit: str = ""
    numerator: int | None = None
    denominator: int | None = None
    pct: int | None = None
    value: float | None = None
    status: str = "neutral"  # pass | fail | neutral
    available: bool = False
    detail: str = ""
    chip: bool = True
    """Also shown as a chip in the run header."""

    @property
    def bar_width(self) -> int:
        return self.pct if self.pct is not None else 0


@dataclass
class DeterministicPanel:
    """Run- or conversation-scoped deterministic metrics."""

    metrics: list[DetMetric] = field(default_factory=list)
    chips: list[DetMetric] = field(default_factory=list)
    has_engineering_rows: bool = False
    availability_note: str = ""


@dataclass
class RunProgress:
    """How far an eval run's judging has got, counted in conversation × eval pairs."""

    run_uuid: uuid.UUID
    status: str
    pairs_total: int
    pairs_pending: int

    @property
    def is_active(self) -> bool:
        return self.status in (JobStatus.PENDING, JobStatus.IN_PROGRESS)

    @property
    def pairs_done(self) -> int:
        return self.pairs_total - self.pairs_pending

    @property
    def pct(self) -> int:
        if not self.pairs_total:
            return 0
        return round(self.pairs_done / self.pairs_total * 100)


def build_run_progress(run: EvalRun) -> RunProgress:
    buckets = overall_buckets(run.results.all())
    return RunProgress(run.uuid, run.status, buckets.tasks_total, buckets.tasks_pending)


@dataclass
class RunSummary:
    uuid: uuid.UUID
    name: str
    status: str
    system: str
    date: object
    advisor_label: str
    buckets: BucketCounts
    conv_count: int
    duration: str | None
    persona_count: int
    goal_count: int
    eval_count: int
    top_eval: EvalStat | None = None
    least_eval: EvalStat | None = None
    deterministic: DeterministicPanel = field(default_factory=DeterministicPanel)
    judge_mode: str = "sync"
    target_interface: str = ""
    grading: GradingCost = field(default_factory=GradingCost)
    dataset_uuid: uuid.UUID | None = None
    dataset_name: str = ""
    dataset_date: object = None
    target_uuid: uuid.UUID | None = None
    target_name: str = ""
    target_detail: str = ""
    persona_model: str = ""
    persona_model_detail: str = ""
    judges_headline: str = ""
    gates_headline: str = ""
    gated_eval_count: int = 0
    estimated_total_usd: float | None = None

    @property
    def pass_pct(self) -> int | None:
        return _pct(self.buckets.pass_rate)

    @property
    def app_pct(self) -> int | None:
        return _pct(self.buckets.applicability_rate)

    @property
    def is_active(self) -> bool:
        return self.status in (JobStatus.PENDING, JobStatus.IN_PROGRESS)

    @property
    def status_key(self) -> str:
        """Which runs-list Status filter the run falls under: completed, running or failed."""
        for key, statuses in RUN_STATUS_FILTERS.items():
            if self.status in statuses:
                return key
        return ""

    @property
    def search_text(self) -> str:
        """What the runs list's search box matches: the run, dataset and target names."""
        return f"{self.name} {self.dataset_name} {self.target_name}".lower()

    @property
    def status_label(self) -> str:
        if self.is_active:
            return "running"
        return self.status.replace("_", " ")

    @property
    def status_bg(self) -> str:
        return status_badge(self.status)[0]

    @property
    def status_fg(self) -> str:
        return status_badge(self.status)[1]

    @property
    def cost_label(self) -> str:
        """Applicability gate + judge spend, derived from the recorded tokens."""
        return self.grading.total_label

    @property
    def estimated_total_label(self) -> str:
        if self.estimated_total_usd is None:
            return ""
        return format_usd(self.estimated_total_usd)

    @property
    def evals_label(self) -> str:
        noun = "eval" if self.eval_count == 1 else "evals"
        return f"{self.eval_count} {noun}"

    @property
    def evals_detail(self) -> str:
        always = self.eval_count - self.gated_eval_count
        if not self.gated_eval_count:
            return "Every eval applies to every conversation"
        return f"{self.gated_eval_count} gated · {always} always apply"

    @property
    def progress(self) -> RunProgress:
        return RunProgress(self.uuid, self.status, self.buckets.tasks_total, self.buckets.tasks_pending)

    @property
    def pass_bg(self) -> str:
        return _rate_colors(self.buckets.pass_rate)[0]

    @property
    def pass_fg(self) -> str:
        return _rate_colors(self.buckets.pass_rate)[1]


def _apply_compare_scope(qs, *, goals: list[uuid.UUID] | None = None):
    """Restrict EvalResult querysets to one or more goal content ids."""
    if goals:
        qs = qs.filter(transcript__goal__content_id__in=goals)
    return qs


def _per_eval_stats(
    run: EvalRun,
    *,
    goals: list[uuid.UUID] | None = None,
) -> list[EvalStat]:
    qs = _apply_compare_scope(run.results.all(), goals=goals)
    grouped = pair_buckets(qs, ("eval_definition__content_id", "eval_definition__slug", "eval_definition__name"))
    stats: list[EvalStat] = []
    dag_ids = set(
        EvalDefinition.objects.filter(content_id__in=[key[0] for key in grouped], dag__isnull=False).values_list("content_id", flat=True)
    )
    for (content_id, slug, name), buckets in grouped.items():
        stats.append(
            EvalStat(
                content_id=content_id,
                slug=slug or "?",
                name=name or slug or "?",
                buckets=buckets,
                is_dag=content_id in dag_ids,
            )
        )
    stats.sort(key=lambda stat: stat.slug)
    return stats


def _run_axis_counts(run: EvalRun) -> tuple[int, int]:
    agg = run.results.aggregate(
        personas=Count("transcript__persona_id", distinct=True),
        goals=Count("transcript__goal_id", distinct=True),
    )
    return agg["personas"] or 0, agg["goals"] or 0


# ---------------------------------------------------------------------------
# Deterministic / engineering metrics
# ---------------------------------------------------------------------------



@dataclass
class DeterministicContribution:
    """What one contributor adds to the panel: its metrics, whether it found rows, and
    the note to show when it found none (how to generate them)."""

    metrics: list[DetMetric] = field(default_factory=list)
    has_rows: bool = False
    note: str = ""


DeterministicContributor = Callable[[EvalRun, list, "Transcript | None"], DeterministicContribution]
"""``(run, transcript_ids, transcript) -> contribution``; registered by apps that compute deterministic checks."""

_contributors: list[DeterministicContributor] = []


def register_deterministic_contributor(contributor: DeterministicContributor) -> DeterministicContributor:
    """Add a contributor (idempotent; usable as a decorator). An installed checks app registers one in ``ready()``."""
    if contributor not in _contributors:
        _contributors.append(contributor)
    return contributor


def deterministic_contributors() -> tuple[DeterministicContributor, ...]:
    return tuple(_contributors)


def _ratio_status(numerator: int, denominator: int) -> str:
    if denominator <= 0:
        return "neutral"
    return "pass" if numerator >= denominator else "fail"


def ratio_metric(
    *,
    key: str,
    name: str,
    description: str,
    numerator: int | None,
    denominator: int | None,
    detail: str = "",
    available: bool,
) -> DetMetric:
    if not available or numerator is None or denominator is None or denominator <= 0:
        return DetMetric(
            key=key,
            name=name,
            kind="ratio",
            description=description,
            display="—",
            available=False,
            status="neutral",
            detail=detail,
            numerator=numerator,
            denominator=denominator,
        )
    pct = round(numerator / denominator * 100)
    return DetMetric(
        key=key,
        name=name,
        kind="ratio",
        description=description,
        numerator=numerator,
        denominator=denominator,
        pct=pct,
        display=f"{pct}%",
        available=True,
        status=_ratio_status(numerator, denominator),
        detail=detail,
    )


def scalar_metric(
    *,
    key: str,
    name: str,
    description: str,
    value: float | None,
    unit: str = "",
    display: str | None = None,
    available: bool,
) -> DetMetric:
    if not available or value is None:
        return DetMetric(
            key=key,
            name=name,
            kind="scalar",
            description=description,
            unit=unit,
            display="—",
            available=False,
            status="neutral",
        )
    if display is None:
        if unit == "ms":
            display = f"{int(round(value))}{unit}"
        elif unit == "chars":
            display = f"{int(round(value))} {unit}"
        else:
            # Keep one decimal for averages like tool-calls/transcript.
            display = f"{value:.1f}" if isinstance(value, float) else str(value)
            if unit:
                display = f"{display}{unit}"
    return DetMetric(
        key=key,
        name=name,
        kind="scalar",
        description=description,
        value=float(value),
        unit=unit,
        display=display,
        available=True,
        status="neutral",
    )


# def _median(values: list[float]) -> float | None:
#     if not values:
#         return None
#     ordered = sorted(values)
#     mid = len(ordered) // 2
#     if len(ordered) % 2:
#         return float(ordered[mid])
#     return (ordered[mid - 1] + ordered[mid]) / 2.0


def build_deterministic_panel(
    run: EvalRun,
    *,
    transcript: Transcript | None = None,
    goals: list[uuid.UUID] | None = None,
) -> DeterministicPanel:
    """Aggregate deterministic metrics for a run or a single conversation.

    The metrics come from the registered contributors (a checks app registers one
    in its ``AppConfig.ready()``). Their
    rows attach to ``SyntheticJob`` transcripts, not to ``EvalRun``, so missing
    rows yield ``—`` plus a note saying how to generate them instead of invented
    values.
    """
    job = run.synthetic_job
    tx_qs = job.transcripts.all()
    if transcript is not None:
        tx_qs = tx_qs.filter(pk=transcript.pk)
    elif goals:
        tx_qs = tx_qs.filter(goal__content_id__in=goals)
    transcript_ids = list(tx_qs.values_list("pk", flat=True))
    transcript_count = len(transcript_ids)

    # Derived metrics from persisted transcript data (always computable when
    # messages / metadata exist — not gated on engineering eval rows).
    # Temporarily hidden from the explorer UI.
    # Restore imports: Message, TranscriptMetadata; and _median.
    # meta_qs = TranscriptMetadata.objects.filter(transcript_id__in=transcript_ids)
    # durations = [
    #     float(v)
    #     for v in meta_qs.exclude(total_duration_ms__isnull=True).values_list(
    #         "total_duration_ms", flat=True
    #     )
    #     if v is not None
    # ]
    # latency = scalar_metric(
    #     key="latency_p50",
    #     name="Response duration p50",
    #     description=(
    #         "Median advisor response duration (total_duration_ms) across "
    #         "assistant messages."
    #     ),
    #     value=_median(durations),
    #     unit="ms",
    #     available=bool(durations),
    # )

    # msg_qs = Message.objects.filter(
    #     transcript_id__in=transcript_ids, type="advisor", is_error=False
    # )
    # lengths: list[int] = []
    # for text in msg_qs.values_list("text_content", flat=True):
    #     cleaned = strip_usage_trailer(text or "").strip()
    #     if cleaned:
    #         lengths.append(len(cleaned))
    # avg_len = (sum(lengths) / len(lengths)) if lengths else None
    # response_length = scalar_metric(
    #     key="response_length",
    #     name="Avg response length",
    #     description="Mean character length of advisor messages.",
    #     value=avg_len,
    #     unit="chars",
    #     available=avg_len is not None,
    # )

    contributions = [contribute(run, transcript_ids, transcript) for contribute in deterministic_contributors()]
    metrics = [m for c in contributions for m in c.metrics]
    chips = [m for m in metrics if m.chip]
    has_engineering_rows = any(c.has_rows for c in contributions)

    note = ""
    if not contributions:
        note = "No deterministic checks are installed in this deployment."
    elif not has_engineering_rows:
        note = " ".join(c.note for c in contributions if c.note)
    elif transcript is None and transcript_count == 0:
        note = "No transcripts available for this synthetic job."

    return DeterministicPanel(
        metrics=metrics,
        chips=chips,
        has_engineering_rows=has_engineering_rows,
        availability_note=note,
    )


def run_evals(run: EvalRun) -> list[EvalDefinition]:
    return list(EvalDefinition.objects.filter(results__eval_run=run).distinct())


def estimate_run_total(run: EvalRun, conversations: int, evals: list[EvalDefinition]) -> float | None:
    """The whole run's estimated grading spend, for a run still judging; None when it can't be priced."""
    batch = run.judge_mode == JudgeMode.BATCH
    transcript_tokens = measure_transcript_tokens(run.synthetic_job)
    estimate = estimate_eval_run(conversations, evals, run.judge_source, run.judges or [], batch, transcript_tokens)
    if not estimate.is_priced:
        return None
    return estimate.total_usd


def build_run_summary(run: EvalRun, *, with_extremes: bool = True) -> RunSummary:
    totals = run.results.aggregate(
        conv_count=Count("transcript_id", distinct=True),
        eval_count=Count("eval_definition_id", distinct=True),
    )
    buckets = overall_buckets(run.results.all())
    persona_count, goal_count = _run_axis_counts(run)

    top_eval = least_eval = None
    if with_extremes:
        rated = [s for s in _per_eval_stats(run) if s.buckets.pass_rate is not None]
        if rated:
            top_eval = max(rated, key=lambda s: s.buckets.pass_rate or 0)
            least_eval = min(rated, key=lambda s: s.buckets.pass_rate or 0)

    job = run.synthetic_job
    target = getattr(job, "target", None)
    evals = run_evals(run)
    gated_eval_count = 0
    for eval_definition in evals:
        if eval_definition.applicability_body.strip():
            gated_eval_count += 1
    conv_count = totals["conv_count"] or 0
    estimated_total = None
    if run.status in (JobStatus.PENDING, JobStatus.IN_PROGRESS):
        estimated_total = estimate_run_total(run, conv_count, evals)

    return RunSummary(
        uuid=run.uuid,
        name=run.name or str(run.uuid)[:8],
        status=run.status,
        system=_system_label(run),
        date=run.created_at,
        advisor_label=_advisor_label(run),
        target_interface=_target_interface(run),
        judge_mode=run.judge_mode,
        buckets=buckets,
        conv_count=conv_count,
        duration=_format_duration(run),
        persona_count=persona_count,
        goal_count=goal_count,
        eval_count=totals["eval_count"] or 0,
        top_eval=top_eval,
        least_eval=least_eval,
        deterministic=build_deterministic_panel(run),
        grading=run_grading_cost(run),
        dataset_uuid=job.uuid,
        dataset_name=job.name or str(job.uuid)[:8],
        dataset_date=job.created_at,
        target_uuid=target.uuid if target is not None else None,
        target_name=target.name if target is not None else "Advisor",
        target_detail=target_detail_label(target),
        persona_model=persona_model_label(job),
        persona_model_detail=persona_model_detail(job),
        judges_headline=judges_summary(run),
        gates_headline=gates_summary(run),
        gated_eval_count=gated_eval_count,
        estimated_total_usd=estimated_total,
    )


ACTIVE_STATUSES = (JobStatus.PENDING, JobStatus.IN_PROGRESS)

# The runs list's Status filter; partial runs count as failed.
RUN_STATUS_FILTERS = {
    "completed": (JobStatus.COMPLETED,),
    "running": ACTIVE_STATUSES,
    "failed": (JobStatus.FAILED, JobStatus.PARTIAL),
}


def list_run_summaries() -> list[RunSummary]:
    """Every evaluation run, newest first."""
    runs = EvalRun.objects.select_related(
        "synthetic_job", "synthetic_job__target"
    ).order_by("-created_at")
    return [build_run_summary(run) for run in runs]


@dataclass
class RunDetail:
    summary: RunSummary
    pipeline: list[PipelineStage]
    params: list[tuple[str, str]]
    deterministic: DeterministicPanel = field(default_factory=DeterministicPanel)


def build_run_detail(run: EvalRun) -> RunDetail:
    summary = build_run_summary(run)
    judges = run_judges_label(run)
    persona_llm = persona_llm_or_default(run.synthetic_job.persona_llm)
    persona_model = f"{persona_llm['provider']}/{persona_llm['model_identifier']}"
    pipeline = [
        PipelineStage(
            stage="Persona roleplay",
            model=persona_model,
            note="Generates the persona, the goal scenario, and the full synthetic conversation.",
        ),
        PipelineStage(
            stage="Applicability gate",
            model=run_gates_label(run),
            note="Decides whether each non-universal criterion applies before it reaches the judge.",
        ),
        PipelineStage(
            stage="Judge panel",
            model=judges,
            note="Grades each applicable criterion as pass or fail with a cited rationale.",
        ),
    ]
    return RunDetail(
        summary=summary,
        pipeline=pipeline,
        params=[],
        deterministic=summary.deterministic,
    )


# ---------------------------------------------------------------------------
# Jobs list + job detail (synthetic jobs, in-progress ones included)
# ---------------------------------------------------------------------------

# Status badge (background, foreground) Tailwind classes per JobStatus /
# TranscriptStatus value; rendered classes reach the DOM so the CDN builds them.
_STATUS_BADGES = {
    "pending": ("bg-na-bg", "text-na-fg"),
    "in_progress": ("bg-accent-tint", "text-accent"),
    "completed": ("bg-chip", "text-ink-2"),
    "failed": ("bg-fail-bg", "text-fail-fg"),
    "partial": ("bg-warn-bg", "text-warn-fg"),
}


def status_badge(status: str) -> tuple[str, str]:
    return _STATUS_BADGES.get(status, ("bg-na-bg", "text-na-fg"))


class _StatusBadgeMixin:
    """Display helpers for a dataclass with a ``status`` field."""

    @property
    def status_label(self) -> str:
        return self.status.replace("_", " ")

    @property
    def status_bg(self) -> str:
        return status_badge(self.status)[0]

    @property
    def status_fg(self) -> str:
        return status_badge(self.status)[1]


@dataclass
class JobSummary(_StatusBadgeMixin):
    """One SyntheticJob card: identity, target, and live transcript progress."""

    uuid: uuid.UUID
    name: str
    status: str
    system: str
    date: object
    advisor_label: str
    target_name: str
    target_interface: str
    transcripts_total: int
    transcripts_pending: int
    transcripts_in_progress: int
    transcripts_completed: int
    transcripts_failed: int
    persona_count: int
    goal_count: int
    duration: str | None
    eval_run_count: int
    advisor_cost: float = 0.0
    advisor_cost_unknown: int = 0
    persona_cost: float = 0.0
    persona_cost_unknown: int = 0
    # Conversations missing either side's cost, for the combined total.
    cost_unknown: int = 0
    target_detail: str = ""
    target_url: str = ""
    target_uuid: uuid.UUID | None = None
    persona_model: str = ""
    persona_model_detail: str = ""
    pair_count: int = 0
    sample_size: int | None = None
    seed: int | None = None
    max_messages: int = 0
    best_pass_pct: int | None = None
    learner_estimate_usd: float | None = None

    @property
    def is_active(self) -> bool:
        return self.status in (JobStatus.PENDING, JobStatus.IN_PROGRESS)

    @property
    def search_text(self) -> str:
        """What the datasets list's search box matches: the dataset, target and persona model names."""
        return f"{self.name} {self.target_name} {self.persona_model}".lower()

    @property
    def transcripts_done(self) -> int:
        return self.transcripts_completed + self.transcripts_failed

    @property
    def transcripts_unfinished(self) -> int:
        return self.transcripts_pending + self.transcripts_in_progress

    @property
    def can_evaluate(self) -> bool:
        return not self.is_active and self.transcripts_completed > 0

    @property
    def axes_label(self) -> str:
        return f"{self.persona_count} × {self.goal_count}"

    @property
    def personas_label(self) -> str:
        noun = "persona" if self.persona_count == 1 else "personas"
        return f"{self.persona_count} {noun}"

    @property
    def goals_label(self) -> str:
        noun = "goal" if self.goal_count == 1 else "goals"
        return f"{self.goal_count} {noun}"

    @property
    def max_messages_label(self) -> str:
        return f"{self.transcripts_total} conversations · up to {self.max_messages} messages each"

    @property
    def runs_per_pair(self) -> int:
        if not self.pair_count:
            return 0
        return self.transcripts_total // self.pair_count

    @property
    def pairing_label(self) -> str:
        """"Every pair · 1 run per pair" or "Random sample · seed 42 · 2 runs per pair"."""
        if self.sample_size:
            base = f"Random sample · seed {self.seed}"
        else:
            base = "Every pair"
        runs = self.runs_per_pair
        noun = "run" if runs == 1 else "runs"
        return f"{base} · {runs} {noun} per pair"

    @property
    def estimated_total_label(self) -> str:
        """Recorded spend so far plus the learner's estimate for unfinished conversations ("" when unpriced)."""
        if self.learner_estimate_usd is None:
            return ""
        return format_reported_usd(self.recorded_cost + self.learner_estimate_usd, self.cost_unknown)

    @property
    def failure_note(self) -> str:
        if self.is_active or not self.transcripts_failed:
            return ""
        noun = "conversation" if self.transcripts_failed == 1 else "conversations"
        if self.status == JobStatus.FAILED:
            return f"Stopped with {self.transcripts_failed} failed {noun}."
        return f"{self.transcripts_failed} {noun} failed; resume the dataset to retry them."

    @property
    def eval_summary(self) -> str:
        """"2 evaluation runs · best pass rate 86%", or "Not evaluated yet"."""
        if not self.eval_run_count:
            return "Not evaluated yet"
        noun = "evaluation run" if self.eval_run_count == 1 else "evaluation runs"
        text = f"{self.eval_run_count} {noun}"
        if self.best_pass_pct is not None:
            text += f" · best pass rate {self.best_pass_pct}%"
        return text

    @property
    def progress_pct(self) -> int:
        if not self.transcripts_total:
            return 0
        return round(self.transcripts_done / self.transcripts_total * 100)

    @property
    def recorded_cost(self) -> float:
        return self.advisor_cost + self.persona_cost

    @property
    def cost_label(self) -> str:
        """Combined total when a single figure is useful; prefer the split labels on cards."""
        return format_reported_usd(self.recorded_cost, self.cost_unknown)

    @property
    def advisor_cost_label(self) -> str:
        return format_reported_usd(self.advisor_cost, self.advisor_cost_unknown)

    @property
    def persona_cost_label(self) -> str:
        return format_reported_usd(self.persona_cost, self.persona_cost_unknown)

    @property
    def recent_meta(self) -> str:
        """"Coach · 212 of 500 done" while running, else "Coach · 500 conversations · Oct 30"."""
        if self.is_active:
            return f"{self.advisor_label} · {self.transcripts_done} of {self.transcripts_total} done"
        noun = "conversation" if self.transcripts_total == 1 else "conversations"
        created = timezone.localtime(self.date)
        return f"{self.advisor_label} · {self.transcripts_total} {noun} · {created:%b} {created.day}"


def cost_or_unknown_label(usd: float | None) -> str:
    """One conversation's advisor or learner cost; None means it was never recorded."""
    if usd is None:
        return "unknown"
    return format_usd(usd)


def conversation_cost_label(coach_usd: float | None, learner_usd: float | None) -> str:
    if coach_usd is not None and learner_usd is not None:
        return format_usd(coach_usd + learner_usd)
    known_usd = (coach_usd or 0.0) + (learner_usd or 0.0)
    return format_reported_usd(known_usd, unknown_count=1)


def build_job_summary(job: SyntheticJob) -> JobSummary:
    counts = job.transcripts.values("status").annotate(c=Count("id"))
    by_status = {row["status"]: row["c"] for row in counts}
    axes = job.transcripts.aggregate(
        personas=Count("persona_id", distinct=True),
        goals=Count("goal_id", distinct=True),
        advisor_cost=Sum("total_cost"),
        advisor_cost_unknown=Count("id", filter=Q(total_cost__isnull=True)),
        persona_cost=Sum("persona_total_cost"),
        persona_cost_unknown=Count("id", filter=Q(persona_total_cost__isnull=True)),
        cost_unknown=Count("id", filter=Q(total_cost__isnull=True) | Q(persona_total_cost__isnull=True)),
    )
    eval_run_count = getattr(job, "n_eval_runs", None)
    if eval_run_count is None:
        eval_run_count = job.eval_runs.count()
    target = getattr(job, "target", None)
    spec = job.generation_spec or {}
    pair_count = job.transcripts.values("persona_id", "goal_id").distinct().count()
    unfinished = by_status.get(TranscriptStatus.PENDING, 0) + by_status.get(TranscriptStatus.IN_PROGRESS, 0)
    learner_estimate = None
    if job.status in ACTIVE_STATUSES:
        learner_estimate = estimate_persona(unfinished, persona_model_label(job), job.max_messages)
    return JobSummary(
        uuid=job.uuid,
        name=job.name or str(job.uuid)[:8],
        status=job.status,
        system=_job_system_label(job),
        date=job.created_at,
        advisor_label=_job_advisor_label(job),
        target_name=target.name if target is not None else "Advisor",
        target_interface=_job_target_interface(job),
        transcripts_total=sum(by_status.values()),
        transcripts_pending=by_status.get(TranscriptStatus.PENDING, 0),
        transcripts_in_progress=by_status.get(TranscriptStatus.IN_PROGRESS, 0),
        transcripts_completed=by_status.get(TranscriptStatus.COMPLETED, 0),
        transcripts_failed=by_status.get(TranscriptStatus.FAILED, 0),
        persona_count=axes["personas"] or 0,
        goal_count=axes["goals"] or 0,
        duration=_format_duration(job),
        eval_run_count=eval_run_count,
        advisor_cost=float(axes["advisor_cost"] or 0.0),
        advisor_cost_unknown=axes["advisor_cost_unknown"],
        persona_cost=float(axes["persona_cost"] or 0.0),
        persona_cost_unknown=axes["persona_cost_unknown"],
        cost_unknown=axes["cost_unknown"],
        target_detail=target_detail_label(target),
        target_url=target.url if target is not None else "",
        target_uuid=target.uuid if target is not None else None,
        persona_model=persona_model_label(job),
        persona_model_detail=persona_model_detail(job),
        pair_count=pair_count,
        sample_size=spec.get("sample_size"),
        seed=spec.get("seed"),
        max_messages=job.max_messages,
        best_pass_pct=best_pass_pct_for_job(job) if eval_run_count else None,
        learner_estimate_usd=learner_estimate,
    )


# "generating" on the datasets list is the runs list's "running".
JOB_STATUS_FILTERS = {
    "completed": (JobStatus.COMPLETED,),
    "generating": ACTIVE_STATUSES,
    "failed": (JobStatus.FAILED, JobStatus.PARTIAL),
}


def list_job_summaries(limit: int | None = None, status: str = "") -> list[JobSummary]:
    jobs = (
        SyntheticJob.objects.select_related("target")
        .annotate(n_eval_runs=Count("eval_runs", distinct=True))
        .order_by("-created_at")
    )
    if status in JOB_STATUS_FILTERS:
        jobs = jobs.filter(status__in=JOB_STATUS_FILTERS[status])
    if limit is not None:
        jobs = jobs[:limit]
    return [build_job_summary(job) for job in jobs]


@dataclass
class JobTranscriptRow(_StatusBadgeMixin):
    uuid: uuid.UUID
    persona_label: str
    goal_label: str
    status: str
    message_count: int
    completion_reason: str
    created_at: object
    advisor_cost: float | None = 0.0
    persona_cost: float | None = 0.0
    pass_pct: int | None = None

    @property
    def cost_label(self) -> str:
        return conversation_cost_label(self.advisor_cost, self.persona_cost)

    @property
    def advisor_cost_label(self) -> str:
        return cost_or_unknown_label(self.advisor_cost)

    @property
    def persona_cost_label(self) -> str:
        return cost_or_unknown_label(self.persona_cost)

    @property
    def pass_bg(self) -> str:
        rate = None if self.pass_pct is None else self.pass_pct / 100.0
        return _rate_colors(rate)[0]


@dataclass
class JobEvalRunLink(_StatusBadgeMixin):
    """One evaluation run of a dataset, as a card on the dataset page or a chip on its conversations."""

    uuid: uuid.UUID
    name: str
    status: str
    created_at: object
    pass_pct: int | None = None
    eval_count: int = 0
    judges_headline: str = ""
    duration: str | None = None
    grading: GradingCost = field(default_factory=GradingCost)

    @property
    def pass_bg(self) -> str:
        rate = None if self.pass_pct is None else self.pass_pct / 100.0
        return _rate_colors(rate)[0]

    @property
    def pass_fg(self) -> str:
        rate = None if self.pass_pct is None else self.pass_pct / 100.0
        return _rate_colors(rate)[1]


def build_job_eval_run_link(run: EvalRun) -> JobEvalRunLink:
    judges_headline = judges_summary(run)
    eval_count = run.results.values("eval_definition_id").distinct().count()
    return JobEvalRunLink(
        uuid=run.uuid,
        name=run.name or str(run.uuid)[:8],
        status=run.status,
        created_at=run.created_at,
        pass_pct=run_pass_pct(run),
        eval_count=eval_count,
        judges_headline=judges_headline,
        duration=_format_duration(run),
        grading=run_grading_cost(run),
    )


def default_pass_run(runs: list[EvalRun]) -> EvalRun | None:
    """The newest completed run, else the newest run of any status (``runs`` is newest first)."""
    for run in runs:
        if run.status == JobStatus.COMPLETED:
            return run
    if runs:
        return runs[0]
    return None


@dataclass
class JobDetail:
    summary: JobSummary
    transcripts: list[JobTranscriptRow]
    eval_runs: list[JobEvalRunLink]
    status_filter: str
    page: int
    pages: int
    total: int
    content_version: str = ""
    pass_run: JobEvalRunLink | None = None

    @property
    def pass_run_query(self) -> str:
        """``&run=<uuid>`` to keep the chosen pass-rate run across pages and filters."""
        if self.pass_run is None:
            return ""
        return f"&run={self.pass_run.uuid}"

    @property
    def has_prev(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.pages

    @property
    def prev_page(self) -> int:
        return self.page - 1

    @property
    def next_page(self) -> int:
        return self.page + 1


JOB_TRANSCRIPTS_PAGE_SIZE = 100


def build_job_detail(
    job: SyntheticJob,
    status: str = "",
    page: int = 1,
    pass_run_uuid: uuid.UUID | None = None,
) -> JobDetail:
    """The job header, its eval runs, and one page of its transcripts (optionally by status).

    Each row's pass rate comes from one eval run: ``pass_run_uuid`` when it belongs to this
    job, else the newest completed run.
    """
    summary = build_job_summary(job)
    qs = job.transcripts.select_related("persona", "goal").order_by("created_at")
    if status not in TranscriptStatus.values:
        status = ""
    if status:
        qs = qs.filter(status=status)
    total = qs.count()
    pages = max(1, -(-total // JOB_TRANSCRIPTS_PAGE_SIZE))
    page = min(max(1, page), pages)
    start = (page - 1) * JOB_TRANSCRIPTS_PAGE_SIZE
    page_transcripts = list(qs[start : start + JOB_TRANSCRIPTS_PAGE_SIZE])

    runs = list(job.eval_runs.order_by("-created_at"))
    pass_run = None
    for run in runs:
        if run.uuid == pass_run_uuid:
            pass_run = run
    if pass_run is None:
        pass_run = default_pass_run(runs)
    pass_pcts: dict[int, int | None] = {}
    if pass_run is not None:
        transcript_ids = [tx.pk for tx in page_transcripts]
        pass_pcts = transcript_pass_pcts(pass_run, transcript_ids)

    rows = []
    for tx in page_transcripts:
        rows.append(
            JobTranscriptRow(
                uuid=tx.uuid,
                persona_label=tx.persona.slug or str(tx.persona.uuid)[:8],
                goal_label=(tx.goal.name or tx.goal.slug) if tx.goal else "(no goal)",
                status=tx.status,
                message_count=tx.message_count,
                completion_reason=tx.completion_reason or "",
                created_at=tx.created_at,
                advisor_cost=tx.total_cost,
                persona_cost=tx.persona_total_cost,
                pass_pct=pass_pcts.get(tx.pk),
            )
        )

    eval_runs = [build_job_eval_run_link(run) for run in runs]
    pass_run_link = None
    for link in eval_runs:
        if pass_run is not None and link.uuid == pass_run.uuid:
            pass_run_link = link
    return JobDetail(
        summary=summary,
        transcripts=rows,
        eval_runs=eval_runs,
        status_filter=status,
        page=page,
        pages=pages,
        total=total,
        content_version=content_version_at(job.created_at),
        pass_run=pass_run_link,
    )


@dataclass
class JobConversation(_StatusBadgeMixin):
    """A transcript viewed through its job (no eval run required)."""

    job: JobSummary
    transcript_uuid: uuid.UUID
    status: str
    completion_reason: str
    persona: AxisPrompt | None
    goal: AxisPrompt | None
    advisor_label: str
    turns: list[Turn]
    advisor_cost: float | None = 0.0
    persona_cost: float | None = 0.0
    message_count: int = 0
    graded_in: list[JobEvalRunLink] = field(default_factory=list)

    @property
    def cost_label(self) -> str:
        return conversation_cost_label(self.advisor_cost, self.persona_cost)

    @property
    def advisor_cost_label(self) -> str:
        return cost_or_unknown_label(self.advisor_cost)

    @property
    def persona_cost_label(self) -> str:
        return cost_or_unknown_label(self.persona_cost)


def graded_in_runs(job: SyntheticJob, tx: Transcript) -> list[JobEvalRunLink]:
    """Every eval run on the job that judged this transcript, with this transcript's pass rate."""
    links = []
    for run in job.eval_runs.filter(results__transcript=tx).distinct().order_by("-created_at"):
        pass_pct = transcript_pass_pcts(run, [tx.pk]).get(tx.pk)
        links.append(
            JobEvalRunLink(
                uuid=run.uuid,
                name=run.name or str(run.uuid)[:8],
                status=run.status,
                created_at=run.created_at,
                pass_pct=pass_pct,
            )
        )
    return links


def build_job_conversation(job: SyntheticJob, transcript_uuid: uuid.UUID) -> JobConversation:
    tx = (
        Transcript.objects.select_related("persona", "goal")
        .prefetch_related("messages", "events")
        .get(uuid=transcript_uuid, parent_job=job)
    )
    persona_prompt = AxisPrompt(
        kind="persona",
        label=tx.persona.slug or str(tx.persona.uuid)[:8],
        body=tx.persona.user_persona,
        id=tx.persona.uuid,
    )
    goal_prompt = None
    if tx.goal:
        goal_prompt = AxisPrompt(
            kind="goal",
            label=tx.goal.name or tx.goal.slug,
            body=tx.goal.body,
            id=tx.goal.uuid,
        )
    return JobConversation(
        job=build_job_summary(job),
        transcript_uuid=tx.uuid,
        status=tx.status,
        completion_reason=tx.completion_reason or "",
        persona=persona_prompt,
        goal=goal_prompt,
        advisor_label=_job_advisor_label(job),
        turns=_build_turns(tx),
        advisor_cost=tx.total_cost,
        persona_cost=tx.persona_total_cost,
        message_count=tx.message_count,
        graded_in=graded_in_runs(job, tx),
    )


# ---------------------------------------------------------------------------
# Grid (personas x goals)
# ---------------------------------------------------------------------------


@dataclass
class GridAxis:
    id: uuid.UUID
    label: str
    pass_pct: int | None


@dataclass
class GridCell:
    status: str  # pass | fail | na | empty
    pass_pct: int | None
    passed: int
    failed: int
    not_applicable: int
    transcript_uuid: uuid.UUID | None
    persona_label: str
    goal_label: str
    bg: str = "var(--canvas)"
    fg: str = "var(--subtle)"


@dataclass
class GridRow:
    persona: GridAxis
    cells: list[GridCell]


@dataclass
class Grid:
    run: EvalRun
    summary: RunSummary
    rows: list[GridRow]
    cols: list[GridAxis]
    conv_count: int
    sort: str


def _cell_status(passed: int, failed: int, na: int) -> tuple[str, int | None]:
    judged = passed + failed
    if judged > 0:
        pct = round(passed / judged * 100)
        return ("pass" if failed == 0 else "fail"), pct
    if na > 0:
        return "na", None
    return "empty", None


def build_grid(run: EvalRun, sort: str = "catalog") -> Grid:
    summary = build_run_summary(run, with_extremes=False)

    # Per-transcript bucket counts.
    tx_counts = {}
    for (transcript_id,), buckets in pair_buckets(run.results.all(), ("transcript_id",)).items():
        tx_counts[transcript_id] = (buckets.passed, buckets.failed, buckets.not_applicable)

    transcripts = (
        Transcript.objects.filter(pk__in=tx_counts.keys())
        .select_related("persona", "goal")
    )

    personas: dict[uuid.UUID, GridAxis] = {}
    goals: dict[uuid.UUID, GridAxis] = {}
    # (persona_uuid, goal_uuid) -> GridCell
    cell_map: dict[tuple[uuid.UUID, uuid.UUID | None], GridCell] = {}

    for tx in transcripts:
        p = tx.persona
        g = tx.goal
        p_id = p.uuid
        g_id = g.uuid if g else None
        p_label = p.slug or str(p.uuid)[:8]
        g_label = (g.name or g.slug) if g else "(no goal)"
        personas.setdefault(p_id, GridAxis(id=p_id, label=p_label, pass_pct=None))
        if g_id is not None:
            goals.setdefault(g_id, GridAxis(id=g_id, label=g_label, pass_pct=None))
        passed, failed, na = tx_counts.get(tx.pk, (0, 0, 0))
        status, pct = _cell_status(passed, failed, na)
        bg, fg = _cell_colors(passed, failed, na)
        cell_map[(p_id, g_id)] = GridCell(
            status=status,
            pass_pct=pct,
            passed=passed,
            failed=failed,
            not_applicable=na,
            transcript_uuid=tx.uuid,
            persona_label=p_label,
            goal_label=g_label,
            bg=bg,
            fg=fg,
        )

    # Per-axis pass rates (for labels + sorting).
    persona_pass = _axis_pass_rates(run, "transcript__persona_id")
    goal_pass = _axis_pass_rates(run, "transcript__goal_id")
    for pid, axis in personas.items():
        axis.pass_pct = _pct(persona_pass.get(pid))
    for gid, axis in goals.items():
        axis.pass_pct = _pct(goal_pass.get(gid))

    persona_list = sorted(personas.values(), key=lambda a: a.label)
    goal_list = sorted(goals.values(), key=lambda a: a.label)

    if sort == "persona_desc":
        persona_list.sort(key=lambda a: (a.pass_pct is None, -(a.pass_pct or 0)))
    elif sort == "persona_asc":
        persona_list.sort(key=lambda a: (a.pass_pct is None, a.pass_pct or 0))
    elif sort == "goal_desc":
        goal_list.sort(key=lambda a: (a.pass_pct is None, -(a.pass_pct or 0)))
    elif sort == "goal_asc":
        goal_list.sort(key=lambda a: (a.pass_pct is None, a.pass_pct or 0))

    rows: list[GridRow] = []
    for persona in persona_list:
        cells: list[GridCell] = []
        for goal in goal_list:
            cell = cell_map.get((persona.id, goal.id))
            if cell is None:
                cell = GridCell(
                    status="empty",
                    pass_pct=None,
                    passed=0,
                    failed=0,
                    not_applicable=0,
                    transcript_uuid=None,
                    persona_label=persona.label,
                    goal_label=goal.label,
                )
            cells.append(cell)
        rows.append(GridRow(persona=persona, cells=cells))

    return Grid(
        run=run,
        summary=summary,
        rows=rows,
        cols=goal_list,
        conv_count=len(cell_map),
        sort=sort,
    )


def _axis_pass_rates(run: EvalRun, group_field: str) -> dict[uuid.UUID, float | None]:
    out: dict[uuid.UUID, float | None] = {}
    for (key,), buckets in pair_buckets(run.results.all(), (group_field,)).items():
        if key is None:
            continue
        # group_field is a *_id (integer PK); resolve to the model's uuid below.
        out[key] = _rate(buckets.passed, buckets.failed)
    # Map integer PKs -> uuids for persona/goal.
    return _remap_pk_to_uuid(group_field, out)


def _rate(passed: int, failed: int) -> float | None:
    judged = (passed or 0) + (failed or 0)
    if judged == 0:
        return None
    return passed / judged


def _remap_pk_to_uuid(
    group_field: str, by_pk: dict
) -> dict[uuid.UUID, float | None]:
    if not by_pk:
        return {}
    if group_field == "transcript__persona_id":
        from careerbench_runner.content.models import Persona

        pairs = Persona.objects.filter(pk__in=by_pk.keys()).values_list("pk", "uuid")
    else:
        from careerbench_runner.content.models import GoalDefinition

        pairs = GoalDefinition.objects.filter(pk__in=by_pk.keys()).values_list(
            "pk", "uuid"
        )
    pk_to_uuid = dict(pairs)
    return {pk_to_uuid[pk]: rate for pk, rate in by_pk.items() if pk in pk_to_uuid}


# ---------------------------------------------------------------------------
# Axis seed-prompt modal
# ---------------------------------------------------------------------------


@dataclass
class AxisPrompt:
    kind: str  # persona | goal
    label: str
    body: str
    id: uuid.UUID | None = None


def build_axis_prompt(kind: str, axis_id: uuid.UUID) -> AxisPrompt:
    if kind == "persona":
        from careerbench_runner.content.models import Persona

        obj = Persona.objects.get(uuid=axis_id)
        return AxisPrompt(
            kind="persona",
            label=obj.slug or str(obj.uuid)[:8],
            body=obj.user_persona,
            id=obj.uuid,
        )
    from careerbench_runner.content.models import GoalDefinition

    obj = GoalDefinition.objects.get(uuid=axis_id)
    return AxisPrompt(
        kind="goal", label=obj.name or obj.slug, body=obj.body, id=obj.uuid
    )


# ---------------------------------------------------------------------------
# Evals list + eval definition drilldown
# ---------------------------------------------------------------------------


@dataclass
class EvalsPage:
    """Single-run Evals tab: LLM stats + deterministic panel + goal filter."""

    summary: RunSummary
    stats: list[EvalStat]
    deterministic: DeterministicPanel
    sort: str
    tab: str
    goals: list[uuid.UUID] = field(default_factory=list)
    goal_options: list[CompareFilterOption] = field(default_factory=list)

    @property
    def filter_qs(self) -> str:
        return goal_filter_qs(self.sort, self.goals)

    @property
    def goal_summary(self) -> str:
        return goal_summary_label(self.goal_options)


def build_evals(
    run: EvalRun,
    sort: str = "pass_asc",
    tab: str = "llm",
    goals: list[uuid.UUID] | None = None,
) -> EvalsPage:
    summary = build_run_summary(run, with_extremes=False)
    goal_options = _compare_filter_options([run])
    selected = _normalize_goals(goal_options, goals)
    scope = selected or None

    stats = _per_eval_stats(run, goals=scope)
    if sort == "pass_asc":
        stats.sort(key=lambda s: (s.buckets.pass_rate is None, s.buckets.pass_rate or 0))
    elif sort == "pass_desc":
        stats.sort(
            key=lambda s: (s.buckets.pass_rate is None, -(s.buckets.pass_rate or 0))
        )
    elif sort == "appl_asc":
        stats.sort(
            key=lambda s: (
                s.buckets.applicability_rate is None,
                s.buckets.applicability_rate or 0,
            )
        )
    elif sort == "appl_desc":
        stats.sort(
            key=lambda s: (
                s.buckets.applicability_rate is None,
                -(s.buckets.applicability_rate or 0),
            )
        )
    else:  # name
        stats.sort(key=lambda s: s.name.lower())

    deterministic = build_deterministic_panel(run, goals=scope)
    return EvalsPage(
        summary=summary,
        stats=stats,
        deterministic=deterministic,
        sort=sort,
        tab=tab,
        goals=selected,
        goal_options=goal_options,
    )


def build_deterministic_evals(run: EvalRun) -> tuple[RunSummary, DeterministicPanel]:
    """Run-level deterministic panel for the Evals family Deterministic tab."""
    summary = build_run_summary(run, with_extremes=False)
    return summary, summary.deterministic


@dataclass
class FailingConversation:
    transcript_uuid: uuid.UUID
    persona_label: str
    goal_label: str
    judge: str
    reasoning: str
    kind: str = "failed"  # failed | error


ERROR_REASONING_PREFIXES = ("DAG step failed: ", "Judge call or parse failed: ")
ERROR_SUMMARY_GROUP_LIMIT = 3
SETTINGS_HINT_MARKERS = ("settings", "api key", "tool server", "explorer → settings")


def display_error_reasoning(text: str) -> str:
    """Reasoning for banners: collapse whitespace and drop the standard failure prefixes."""
    cleaned = " ".join((text or "").split())
    for prefix in ERROR_REASONING_PREFIXES:
        if cleaned.startswith(prefix):
            return cleaned[len(prefix) :]
    return cleaned


def reasoning_points_to_settings(text: str) -> bool:
    lowered = (text or "").lower()
    return any(marker in lowered for marker in SETTINGS_HINT_MARKERS)


@dataclass
class ErrorReasonGroup:
    count: int
    text: str
    full_text: str

    @property
    def points_to_settings(self) -> bool:
        return reasoning_points_to_settings(self.full_text) or reasoning_points_to_settings(self.text)


@dataclass
class ErrorSummary:
    count: int
    groups: list[ErrorReasonGroup] = field(default_factory=list)

    @property
    def points_to_settings(self) -> bool:
        return any(group.points_to_settings for group in self.groups)


def build_error_summary(run: EvalRun, *, group_limit: int = ERROR_SUMMARY_GROUP_LIMIT) -> ErrorSummary:
    """Pair-level error count plus the most common distinct reason strings on errored rows."""
    pair_error_count = overall_buckets(run.results.all()).errors
    if pair_error_count == 0:
        return ErrorSummary(count=0)

    # One reason per conversation × eval pair (first errored vote's reasoning).
    by_pair: dict[tuple[Any, Any], str] = {}
    for eval_id, transcript_id, reasoning in (
        run.results.filter(error=True)
        .exclude(reasoning="")
        .order_by("pk")
        .values_list("eval_definition_id", "transcript_id", "reasoning")
    ):
        by_pair.setdefault((eval_id, transcript_id), reasoning)

    tallies: Counter[str] = Counter()
    full_by_display: dict[str, str] = {}
    for reasoning in by_pair.values():
        display = display_error_reasoning(reasoning)
        if not display:
            continue
        tallies[display] += 1
        full_by_display.setdefault(display, reasoning.strip())

    groups = [
        ErrorReasonGroup(count=count, text=text, full_text=full_by_display[text])
        for text, count in tallies.most_common(group_limit)
    ]
    return ErrorSummary(count=pair_error_count, groups=groups)


TOOL_CALL_TEXT_CAP = 160


@dataclass(frozen=True)
class ToolCallView:
    """One MCP tool call an eval's step made, cut to a line."""

    stage: str  # the step that made it
    tool: str
    args: str
    result: str
    is_error: bool


def tool_call_views(res) -> list[ToolCallView]:
    """The steps' tool calls in call order, as the conversation page lists them under the reasoning."""
    return [
        ToolCallView(
            stage=str(call.get("step") or ""),
            tool=str(call.get("tool") or ""),
            args=json.dumps(call.get("input") or {}, ensure_ascii=False)[:TOOL_CALL_TEXT_CAP],
            result=str(call.get("result") or "")[:TOOL_CALL_TEXT_CAP],
            is_error=bool(call.get("is_error")),
        )
        for call in res.tool_calls or []
    ]


@dataclass
class EvalDefinitionView:
    content_id: uuid.UUID
    slug: str
    name: str
    description: str
    scope: str
    stat: EvalStat
    judge_body: str
    applicability_body: str
    failing: list[FailingConversation]
    failing_total: int
    graph: Any = None  # dag_queries.DagGraph, for an eval declared as steps
    steps: list[Any] = field(default_factory=list)  # dag_queries.StepDefinition


FAIL_SAMPLE_CAP = 25


def _problem_conversation(res) -> FailingConversation:
    tx = res.transcript
    judge = f"{res.judge_provider}/{res.judge_model}".strip("/")
    kind = "error" if (res.error or res.status == EvalResultStatus.FAILED) else "failed"
    reasoning = (res.reasoning or res.applicability_reasoning or "").strip()
    if kind == "error":
        reasoning = display_error_reasoning(reasoning) or reasoning
    return FailingConversation(
        transcript_uuid=tx.uuid,
        persona_label=(tx.persona.slug or str(tx.persona.uuid)[:8]),
        goal_label=(tx.goal.name or tx.goal.slug) if tx.goal else "(no goal)",
        judge=judge or "—",
        reasoning=reasoning,
        kind=kind,
    )


def build_eval_definition(run: EvalRun, eval_id: uuid.UUID) -> EvalDefinitionView:
    definition = EvalDefinition.objects.get(content_id=eval_id)
    stat = EvalStat(
        content_id=definition.content_id,
        slug=definition.slug,
        name=definition.name or definition.slug,
        buckets=overall_buckets(run.results.filter(eval_definition=definition)),
    )

    related = ("transcript", "transcript__persona", "transcript__goal")
    error_qs = (
        run.results.filter(eval_definition=definition)
        .filter(Q(error=True) | Q(status=EvalResultStatus.FAILED))
        .select_related(*related)
        .order_by("transcript__persona__slug")
    )
    fail_qs = (
        run.results.filter(
            eval_definition=definition,
            applicable=True,
            passed=False,
            error=False,
        )
        .exclude(status=EvalResultStatus.FAILED)
        .select_related(*related)
        .order_by("transcript__persona__slug")
    )
    error_total = error_qs.count()
    fail_total = fail_qs.count()
    failing_total = error_total + fail_total
    failing: list[FailingConversation] = []
    # Errors first so auth / infrastructure failures surface above ordinary fails.
    for res in error_qs[:FAIL_SAMPLE_CAP]:
        failing.append(_problem_conversation(res))
    remaining = FAIL_SAMPLE_CAP - len(failing)
    if remaining > 0:
        for res in fail_qs[:remaining]:
            failing.append(_problem_conversation(res))

    scope = (
        "Applicability-gated" if definition.applicability_body.strip() else "Always applicable"
    )
    graph, steps = None, []
    if definition.dag:
        from careerbench_runner.explorer import dag_queries

        scope = "Declared as steps"
        graph = dag_queries.layout(definition.dag, href=lambda step_id: f"#def-step-{step_id}",
                                   judge_config=definition.judge_config)
        steps = dag_queries.step_definitions(definition.dag, judge_config=definition.judge_config)
    return EvalDefinitionView(
        graph=graph,
        steps=steps,
        content_id=definition.content_id,
        slug=definition.slug,
        name=definition.name or definition.slug,
        description=definition.description,
        scope=scope,
        stat=stat,
        judge_body=definition.judge_body,
        applicability_body=definition.applicability_body,
        failing=failing,
        failing_total=failing_total,
    )


# ---------------------------------------------------------------------------
# Conversation view
# ---------------------------------------------------------------------------


@dataclass
class AdvisorEvent:
    """Advisor-side event (tool call, result, thinking) behind an agent-driven turn."""

    kind: str
    name: str
    detail: str
    is_error: bool = False


@dataclass
class Turn:
    role_label: str
    text: str
    is_advisor: bool
    segments: list[TurnSegment] = field(default_factory=list)
    events: list[AdvisorEvent] = field(default_factory=list)

    @property
    def tool_call_count(self) -> int:
        return sum(1 for e in self.events if e.kind == "tool_use")


_EVENT_DETAIL_CHARS = 200


def _event_views(events) -> list[AdvisorEvent]:
    views: list[AdvisorEvent] = []
    for event in events:
        payload = event.payload or {}
        if event.kind == "tool_use":
            detail = json.dumps(payload.get("input"), default=str) if payload.get("input") else ""
        elif event.kind == "tool_result":
            detail = str(payload.get("content") or "")
        elif event.kind == "thinking":
            detail = str(payload.get("thinking") or "")
        else:
            continue  # SDK system messages are noise in a transcript view
        views.append(
            AdvisorEvent(
                kind=event.kind,
                name=event.name or "",
                detail=detail[:_EVENT_DETAIL_CHARS] + ("…" if len(detail) > _EVENT_DETAIL_CHARS else ""),
                is_error=event.is_error,
            )
        )
    return views


@dataclass
class ConvVote:
    """One judge's vote on a criterion, listed under the criterion's verdict when it has several."""

    judge: str
    status: str  # pass | fail | na | error | pending
    reasoning: str


@dataclass
class StepStripItem:
    """One step on the conversation card's compact status strip for a DAG eval."""

    id: str
    status: str  # ran | skipped | error | not_run

    @property
    def status_label(self) -> str:
        from careerbench_runner.explorer.dag_queries import STATUS_LABELS

        return STATUS_LABELS.get(self.status, self.status)


@dataclass
class DetailField:
    """One field of a step's output, laid out for reading: a value, or a table for a list of objects."""

    name: str
    hint: str = ""
    value: str = ""
    columns: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)


@dataclass
class JudgeWorking:
    """One judge slot's result for one conversation × eval: the verdict, and for an eval declared as steps, each step's."""

    status: str  # pass | fail | na | error | pending
    judge: str
    reasoning: str
    applicability_reasoning: str
    graph: Any = None  # dag_queries.DagGraph, for an eval declared as steps
    steps: list[Any] = field(default_factory=list)  # dag_queries.StepOutcome


@dataclass
class EvalResultView:
    content_id: uuid.UUID
    slug: str
    name: str
    transcript_uuid: uuid.UUID
    slots: list[JudgeWorking]
    is_dag: bool = False
    focus_step: str = ""


def _detail_text(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:.3g}"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _schema_order(schema: dict) -> list[str]:
    """Property names in the author's order. Postgres jsonb drops object key order, so ``required``
    (an array, which keeps it) comes first, then any other properties."""
    required = [str(key) for key in schema.get("required") or []]
    return list(dict.fromkeys([*required, *(schema.get("properties") or {})]))


def detail_fields(details: dict, schema: dict | None) -> list[DetailField]:
    """A step's output in schema order.

    Labels come from the schema's property descriptions; a list of objects becomes a table with
    the item schema's columns. Keys the schema doesn't list follow, so nothing stored is hidden.
    """
    schema = schema or {}
    properties = schema.get("properties") or {}
    listed = [key for key in _schema_order(schema) if key in details]
    order = listed + [key for key in details if key not in listed]
    fields = []
    for key in order:
        value, spec = details[key], properties.get(key) or {}
        item = DetailField(name=key, hint=str(spec.get("description") or ""))
        if isinstance(value, list) and value and all(isinstance(entry, dict) for entry in value):
            item_props = _schema_order(spec.get("items") or {})
            item.columns = item_props + [k for entry in value for k in entry if k not in item_props]
            item.columns = list(dict.fromkeys(item.columns))
            item.rows = [[_detail_text(entry.get(column)) for column in item.columns] for entry in value]
        elif isinstance(value, list):
            item.value = ", ".join(_detail_text(entry) for entry in value) or "—"
        else:
            item.value = _detail_text(value)
        fields.append(item)
    return fields


def build_eval_result(run: EvalRun, transcript_uuid: uuid.UUID, eval_id: uuid.UUID, focus_step: str = "") -> EvalResultView:
    """Every judge slot's result for one conversation × eval, with each judge's working (or each step's)."""
    definition = EvalDefinition.objects.get(content_id=eval_id)
    results = run.results.filter(transcript__uuid=transcript_uuid, eval_definition=definition).order_by("vote_index", "created_at")
    if not results:
        raise EvalDefinition.DoesNotExist(f"no result for this conversation and eval in run {run.uuid}")
    if definition.dag:
        return _dag_eval_result(definition, results, transcript_uuid, focus_step)
    slots = []
    for res in results:
        slots.append(
            JudgeWorking(
                status=_conv_status(res),
                judge=f"{res.judge_provider}/{res.judge_model}".strip("/") or "—",
                reasoning=(res.reasoning or "").strip(),
                # An eval without a gate records a stock line here; only a real gate's reasoning is worth showing.
                applicability_reasoning=(res.applicability_reasoning or "").strip() if definition.applicability_body else "",
            )
        )
    return EvalResultView(
        content_id=definition.content_id,
        slug=definition.slug,
        name=definition.name or definition.slug,
        transcript_uuid=transcript_uuid,
        slots=slots,
    )


def _dag_eval_result(definition: EvalDefinition, results, transcript_uuid: uuid.UUID, focus_step: str) -> EvalResultView:
    """An eval declared as steps: per judge slot, the step graph coloured by status and every step's result."""
    from careerbench_runner.explorer import dag_queries

    spec = definition.dag
    slots = []
    for res in results:
        anchor = f"slot{res.vote_index}-{res.judge_model}".replace("/", "-").replace(".", "-")
        statuses = dag_queries.step_statuses(spec, res.details or {})
        slots.append(
            JudgeWorking(
                status=_conv_status(res),
                judge=f"{res.judge_provider}/{res.judge_model}".strip("/") or "—",
                reasoning=(res.reasoning or "").strip(),
                applicability_reasoning="",
                graph=dag_queries.layout(spec, statuses, href=lambda step_id, a=anchor: f"#{a}-{step_id}"),
                steps=[(anchor, outcome) for outcome in dag_queries.step_outcomes(spec, res.details or {}, res.tool_calls or [], detail_fields)],
            )
        )
    return EvalResultView(
        content_id=definition.content_id, slug=definition.slug, name=definition.name or definition.slug,
        transcript_uuid=transcript_uuid, slots=slots, is_dag=True, focus_step=focus_step,
    )


@dataclass
class ConvEvalResult:
    name: str
    slug: str
    status: str  # pass | fail | na | error: the criterion's verdict, by majority of its votes; pending while any vote is
    reasoning: str
    judge: str
    content_id: uuid.UUID | None = None
    votes: list[ConvVote] = field(default_factory=list)  # every vote, when there is more than one
    gate_reasoning: str = ""  # why the criterion applies, shown once when the votes do not carry it
    gate_model: str = ""  # the gate that ruled it out, for a not-applicable criterion
    tool_calls: list[ToolCallView] = field(default_factory=list)
    is_dag: bool = False
    step_strip: list[StepStripItem] = field(default_factory=list)

    @property
    def panel_label(self) -> str:
        """"Steps" / "Gate step" for DAGs; else judge-panel wording for classic evals."""
        if self.is_dag:
            if self.status == "na":
                return "Gate step"
            if self.status == "error":
                return "Steps · error"
            return "Steps"
        if self.status == "na":
            return "Applicability gate"
        if not self.votes:
            return "Single judge"
        passing = 0
        for vote in self.votes:
            if vote.status == "pass":
                passing += 1
        count = len(self.votes)
        return f"Majority of {count} judges · {passing} of {count} pass"

    @property
    def card_votes(self) -> list[ConvVote]:
        """The lines under the criterion: each vote, or the one judge (the gate's model when n/a)."""
        if self.votes:
            return self.votes
        judge = self.judge
        if self.status == "na" and self.gate_model:
            judge = self.gate_model
        return [ConvVote(judge=judge, status=self.status, reasoning=self.reasoning)]


@dataclass
class Conversation:
    run: EvalRun
    transcript_uuid: uuid.UUID
    persona: AxisPrompt | None
    goal: AxisPrompt | None
    advisor_label: str
    turns: list[Turn]
    eval_results: list[ConvEvalResult]
    passed: int
    failed: int
    not_applicable: int
    errors: int
    pass_pct: int | None = field(default=None)
    pending: int = 0
    deterministic: DeterministicPanel = field(default_factory=DeterministicPanel)
    transcript_status: str = ""
    completion_reason: str = ""
    message_count: int = 0
    learner_cost: float | None = 0.0
    coach_cost: float | None = 0.0
    grading: GradingCost = field(default_factory=GradingCost)
    target_name: str = ""
    target_interface: str = ""
    persona_model: str = ""
    judges_headline: str = ""
    dataset_uuid: uuid.UUID | None = None
    dataset_name: str = ""

    @property
    def transcript_status_label(self) -> str:
        return self.transcript_status.replace("_", " ")

    @property
    def learner_cost_label(self) -> str:
        return cost_or_unknown_label(self.learner_cost)

    @property
    def coach_cost_label(self) -> str:
        return cost_or_unknown_label(self.coach_cost)

    @property
    def gate_cost_label(self) -> str:
        return format_precise_usd(self.grading.gate_usd)

    @property
    def judges_cost_label(self) -> str:
        return format_precise_usd(self.grading.judges_usd)

    @property
    def pass_bg(self) -> str:
        rate = None if self.pass_pct is None else self.pass_pct / 100.0
        return _rate_colors(rate)[0]

    @property
    def pass_fg(self) -> str:
        rate = None if self.pass_pct is None else self.pass_pct / 100.0
        return _rate_colors(rate)[1]


def result_status(res) -> str:
    """pass | fail | na | error | pending for one result row."""
    return _conv_status(res)


def _conv_status(res) -> str:
    if res.status in (EvalResultStatus.PENDING, EvalResultStatus.IN_PROGRESS):
        return "pending"
    if res.error or res.status == EvalResultStatus.FAILED:
        return "error"
    if not res.applicable:
        return "na"
    if res.passed:
        return "pass"
    return "fail"


def _build_turns(tx: Transcript) -> list[Turn]:
    """Ordered persona/advisor turns for a transcript (error turns skipped)."""
    turns: list[Turn] = []
    events_by_message: dict = {}
    for event in tx.events.all():
        events_by_message.setdefault(event.message_uuid, []).append(event)
    for msg in tx.messages.filter(is_error=False).order_by("sequence_number"):
        segments = parse_turn_segments(msg.text_content)
        if not segments:
            continue
        text = "\n\n".join(
            seg.text for seg in segments if seg.kind == "text" and seg.text
        )
        if msg.type == "learner":
            turns.append(
                Turn(
                    role_label="Persona",
                    text=text or segments[0].text,
                    is_advisor=False,
                    segments=segments,
                )
            )
        elif msg.type == "advisor":
            turns.append(
                Turn(
                    role_label="Advisor",
                    text=text or (segments[0].text if segments else ""),
                    is_advisor=True,
                    segments=segments,
                    events=_event_views(events_by_message.get(msg.uuid, [])),
                )
            )
    return turns


def build_conversation(run: EvalRun, transcript_uuid: uuid.UUID) -> Conversation:
    tx = (
        Transcript.objects.select_related("persona", "goal")
        .prefetch_related("messages", "events")
        .get(uuid=transcript_uuid, parent_job=run.synthetic_job)
    )

    turns = _build_turns(tx)

    results = (
        run.results.filter(transcript=tx)
        .select_related("eval_definition")
        .order_by("eval_definition__slug", "created_at")
    )
    # One row per criterion, decided by majority of its votes like the run's pass rate; a
    # criterion judged by several votes lists each of them under its verdict.
    by_eval: dict[int, list[EvalResult]] = {}
    for res in results:
        by_eval.setdefault(res.eval_definition_id, []).append(res)
    eval_results: list[ConvEvalResult] = []
    counts = {"pass": 0, "fail": 0, "na": 0, "error": 0, "pending": 0}
    for rows in by_eval.values():
        status = _reduce_results_status(rows)
        counts[status] += 1
        votes = [
            ConvVote(
                judge=f"{res.judge_provider}/{res.judge_model}".strip("/") or "applicability gate",
                status=_conv_status(res),
                reasoning=_vote_reasoning(res),
            )
            for res in rows
        ]
        gate_reasoning = ""
        if status != "na" and (len(rows) > 1 or status == "pending"):
            gate_reasoning = next(
                (res.applicability_reasoning.strip() for res in rows if res.applicable and res.applicability_reasoning.strip()),
                "",
            )
        definition = rows[0].eval_definition
        gate_model = ""
        if status == "na":
            gate_model = gate_model_for(run, definition.content_id)
        is_dag = bool(definition.dag)
        reasoning = _dag_card_reasoning(rows, status, definition) if is_dag else _pick_verdict(rows, status)
        step_strip = dag_step_strip(definition, rows[0].details) if is_dag else []
        eval_results.append(
            ConvEvalResult(
                name=definition.name or definition.slug,
                slug=definition.slug,
                status=status,
                reasoning=reasoning,
                judge=", ".join(vote.judge for vote in votes),
                content_id=definition.content_id,
                votes=votes if len(votes) > 1 else [],
                gate_reasoning=gate_reasoning,
                gate_model=gate_model,
                # Classic cards keep a tool-call preview; DAG cards use the step strip instead.
                tool_calls=[] if is_dag else list(dict.fromkeys(view for res in rows for view in tool_call_views(res))),
                is_dag=is_dag,
                step_strip=step_strip,
            )
        )
    passed, failed, na, errors = counts["pass"], counts["fail"], counts["na"], counts["error"]

    persona_prompt = AxisPrompt(
        kind="persona",
        label=tx.persona.slug or str(tx.persona.uuid)[:8],
        body=tx.persona.user_persona,
        id=tx.persona.uuid,
    )
    goal_prompt = None
    if tx.goal:
        goal_prompt = AxisPrompt(
            kind="goal",
            label=tx.goal.name or tx.goal.slug,
            body=tx.goal.body,
            id=tx.goal.uuid,
        )

    pass_pct = _pct(_rate(passed, failed))
    job = run.synthetic_job
    target = getattr(job, "target", None)
    return Conversation(
        run=run,
        transcript_uuid=tx.uuid,
        persona=persona_prompt,
        goal=goal_prompt,
        advisor_label=_advisor_label(run),
        turns=turns,
        eval_results=eval_results,
        passed=passed,
        failed=failed,
        not_applicable=na,
        errors=errors,
        pass_pct=pass_pct,
        pending=counts["pending"],
        deterministic=build_deterministic_panel(run, transcript=tx),
        transcript_status=tx.status,
        completion_reason=tx.completion_reason or "",
        message_count=tx.message_count,
        learner_cost=tx.persona_total_cost,
        coach_cost=tx.total_cost,
        grading=run_grading_cost(run, run.results.filter(transcript=tx)),
        target_name=target.name if target is not None else "Advisor",
        target_interface=_target_interface(run),
        persona_model=persona_model_label(job),
        judges_headline=judges_summary(run),
        dataset_uuid=job.uuid,
        dataset_name=job.name or str(job.uuid)[:8],
    )


# ---------------------------------------------------------------------------
# Compare runs (2-3 runs side by side)
# ---------------------------------------------------------------------------


@dataclass
class CompareColumn:
    """One run in the compare header / a table column."""

    run_uuid: uuid.UUID
    name: str
    advisor_label: str
    pass_pct: int | None
    is_baseline: bool
    delta: int | None  # overall pass-rate points vs baseline
    better: int
    worse: int
    flat: int


@dataclass
class CompareCell:
    """One run's score for one eval row."""

    run_uuid: uuid.UUID
    pass_pct: int | None
    delta: int | None  # vs baseline; None for the baseline column or when either side is missing
    is_baseline: bool
    present: bool
    bar_bg: str
    bar_fg: str
    judged: int | None = None  # applicable rows with a verdict (passed + failed)
    not_applicable: int | None = None


@dataclass
class CompareRow:
    content_id: uuid.UUID | None
    slug: str
    name: str
    cells: list[CompareCell]  # aligned with Comparison.columns order (baseline first)
    spread: int  # max-min pass_pct across present runs, for the "most divergent" sort


@dataclass
class CompareDetCell:
    run_uuid: uuid.UUID
    display: str
    pct: int | None
    delta: int | None  # ratio metrics only
    is_baseline: bool
    available: bool


@dataclass
class CompareDetRow:
    key: str
    name: str
    kind: str  # ratio | scalar
    description: str
    cells: list[CompareDetCell]
    spread: int


@dataclass
class CompareFilterOption:
    """One goal choice in the goal filter dropdown."""

    id: uuid.UUID
    label: str
    selected: bool = False


def goal_summary_label(options: list[CompareFilterOption]) -> str:
    selected = [o for o in options if o.selected]
    if not selected:
        return "Goal: all"
    if len(selected) == 1:
        return f"Goal: {selected[0].label}"
    return f"Goal: {len(selected)} selected"


def _normalize_goals(
    options: list[CompareFilterOption],
    goals: list[uuid.UUID] | None,
) -> list[uuid.UUID]:
    known = {opt.id for opt in options}
    selected: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for gid in goals or []:
        if gid not in known or gid in seen:
            continue
        seen.add(gid)
        selected.append(gid)
    for opt in options:
        opt.selected = opt.id in seen
    return selected


def goal_filter_qs(sort: str, goals: list[uuid.UUID]) -> str:
    parts: list[str] = [f"sort={sort}"]
    for gid in goals:
        parts.append(f"goal={gid}")
    return "&".join(parts)


@dataclass
class Comparison:
    columns: list[CompareColumn]
    rows: list[CompareRow]
    det_rows: list[CompareDetRow]
    tab: str  # llm | deterministic
    sort: str
    baseline_uuid: uuid.UUID
    runs_param: str  # "uuid,uuid,uuid" (baseline first) for links
    run_count: int
    goals: list[uuid.UUID] = field(default_factory=list)
    goal_options: list[CompareFilterOption] = field(default_factory=list)

    @property
    def filter_qs(self) -> str:
        """Query-string fragment (sans leading &) for preserving filters in links."""
        return goal_filter_qs(self.sort, self.goals)

    @property
    def goal_summary(self) -> str:
        return goal_summary_label(self.goal_options)


def _order_runs(runs: list[EvalRun], baseline_uuid: uuid.UUID) -> list[EvalRun]:
    baseline = next((r for r in runs if r.uuid == baseline_uuid), runs[0])
    rest = [r for r in runs if r.uuid != baseline.uuid]
    return [baseline] + rest


def _compare_filter_options(runs: list[EvalRun]) -> list[CompareFilterOption]:
    """Goals present across the compared runs' transcripts."""
    rows = (
        Transcript.objects.filter(parent_job_id__in=[r.synthetic_job_id for r in runs])
        .filter(goal__isnull=False)
        .exclude(goal__content_id__isnull=True)
        .values("goal__content_id", "goal__name", "goal__slug")
        .distinct()
    )
    goals_by_id: dict[uuid.UUID, str] = {}
    for row in rows:
        goal_cid = row["goal__content_id"]
        if goal_cid is None or goal_cid in goals_by_id:
            continue
        goals_by_id[goal_cid] = (
            row["goal__name"] or row["goal__slug"] or str(goal_cid)[:8]
        )
    return sorted(
        (
            CompareFilterOption(id=gid, label=label)
            for gid, label in goals_by_id.items()
        ),
        key=lambda o: o.label.lower(),
    )


def _overall_pass_pct(
    run: EvalRun,
    *,
    goals: list[uuid.UUID] | None = None,
) -> int | None:
    qs = _apply_compare_scope(run.results.all(), goals=goals)
    return _pct(overall_buckets(qs).pass_rate)


def _build_compare_rows(
    ordered_runs: list[EvalRun],
    baseline: EvalRun,
    sort: str,
    *,
    goals: list[uuid.UUID] | None = None,
) -> list[CompareRow]:
    # Per-run per-eval stats indexed by content_id, plus an ordered eval union.
    stats_by_run: dict[uuid.UUID, dict[uuid.UUID, EvalStat]] = {}
    eval_order: list[uuid.UUID] = []
    eval_meta: dict[uuid.UUID, tuple[str, str]] = {}
    for run in ordered_runs:
        indexed: dict[uuid.UUID, EvalStat] = {}
        for stat in _per_eval_stats(run, goals=goals):
            cid = stat.content_id
            if cid is None:
                continue
            indexed[cid] = stat
            if cid not in eval_meta:
                eval_meta[cid] = (stat.slug, stat.name)
                eval_order.append(cid)
        stats_by_run[run.uuid] = indexed

    rows: list[CompareRow] = []
    for cid in eval_order:
        slug, name = eval_meta[cid]
        baseline_stat = stats_by_run[baseline.uuid].get(cid)
        baseline_pct = baseline_stat.pass_pct if baseline_stat else None

        cells: list[CompareCell] = []
        present_pcts: list[int] = []
        for run in ordered_runs:
            stat = stats_by_run[run.uuid].get(cid)
            pct = stat.pass_pct if stat else None
            is_base = run.uuid == baseline.uuid
            delta = None
            if not is_base and pct is not None and baseline_pct is not None:
                delta = pct - baseline_pct
            if pct is not None:
                present_pcts.append(pct)
            rate = None if pct is None else pct / 100.0
            bar_bg, bar_fg = _rate_colors(rate)
            cells.append(
                CompareCell(
                    run_uuid=run.uuid,
                    pass_pct=pct,
                    delta=delta,
                    is_baseline=is_base,
                    present=stat is not None,
                    bar_bg=bar_bg,
                    bar_fg=bar_fg,
                    judged=stat.buckets.judged if stat else None,
                    not_applicable=stat.buckets.not_applicable if stat else None,
                )
            )
        spread = (max(present_pcts) - min(present_pcts)) if len(present_pcts) >= 2 else 0
        rows.append(
            CompareRow(content_id=cid, slug=slug, name=name, cells=cells, spread=spread)
        )

    _sort_compare_rows(rows, sort)
    return rows


def _sort_compare_rows(rows: list[CompareRow], sort: str) -> None:
    if sort == "pass_asc":
        rows.sort(
            key=lambda r: (r.cells[0].pass_pct is None, r.cells[0].pass_pct or 0, r.name.lower())
        )
    elif sort == "pass_desc":
        rows.sort(
            key=lambda r: (r.cells[0].pass_pct is None, -(r.cells[0].pass_pct or 0), r.name.lower())
        )
    elif sort == "name":
        rows.sort(key=lambda r: r.name.lower())
    else:  # divergent (default)
        rows.sort(key=lambda r: (-r.spread, r.name.lower()))


def _build_compare_columns(
    ordered_runs: list[EvalRun],
    baseline: EvalRun,
    rows: list[CompareRow],
    *,
    goals: list[uuid.UUID] | None = None,
) -> list[CompareColumn]:
    baseline_overall = _overall_pass_pct(baseline, goals=goals)
    columns: list[CompareColumn] = []
    for run in ordered_runs:
        is_base = run.uuid == baseline.uuid
        better = worse = flat = 0
        if not is_base:
            for row in rows:
                baseline_cell = row.cells[0]  # baseline is always the first column
                run_cell = next(c for c in row.cells if c.run_uuid == run.uuid)
                if baseline_cell.pass_pct is None or run_cell.pass_pct is None:
                    continue
                if run_cell.pass_pct > baseline_cell.pass_pct:
                    better += 1
                elif run_cell.pass_pct < baseline_cell.pass_pct:
                    worse += 1
                else:
                    flat += 1
        run_overall = _overall_pass_pct(run, goals=goals)
        overall_delta = None
        if not is_base and run_overall is not None and baseline_overall is not None:
            overall_delta = run_overall - baseline_overall
        columns.append(
            CompareColumn(
                run_uuid=run.uuid,
                name=run.name or str(run.uuid)[:8],
                advisor_label=_advisor_label(run),
                pass_pct=run_overall,
                is_baseline=is_base,
                delta=overall_delta,
                better=better,
                worse=worse,
                flat=flat,
            )
        )
    return columns


def _build_compare_det_rows(
    ordered_runs: list[EvalRun],
    baseline: EvalRun,
    *,
    goals: list[uuid.UUID] | None = None,
) -> list[CompareDetRow]:
    panels = {
        run.uuid: build_deterministic_panel(run, goals=goals)
        for run in ordered_runs
    }

    key_order: list[str] = []
    meta: dict[str, tuple[str, str, str]] = {}
    for run in ordered_runs:
        for metric in panels[run.uuid].metrics:
            if metric.key in meta:
                continue
            meta[metric.key] = (metric.name, metric.kind, metric.description)
            key_order.append(metric.key)

    rows: list[CompareDetRow] = []
    for key in key_order:
        name, kind, description = meta[key]
        baseline_metric = _metric_for(panels[baseline.uuid], key)
        baseline_pct = baseline_metric.pct if baseline_metric else None

        cells: list[CompareDetCell] = []
        present_pcts: list[int] = []
        for run in ordered_runs:
            metric = _metric_for(panels[run.uuid], key)
            is_base = run.uuid == baseline.uuid
            available = bool(metric and metric.available)
            pct = metric.pct if (metric and available) else None
            delta = None
            if not is_base and kind == "ratio" and pct is not None and baseline_pct is not None:
                delta = pct - baseline_pct
            if pct is not None:
                present_pcts.append(pct)
            cells.append(
                CompareDetCell(
                    run_uuid=run.uuid,
                    display=metric.display if metric else "—",
                    pct=pct,
                    delta=delta,
                    is_baseline=is_base,
                    available=available,
                )
            )
        spread = (max(present_pcts) - min(present_pcts)) if len(present_pcts) >= 2 else 0
        rows.append(
            CompareDetRow(
                key=key, name=name, kind=kind, description=description, cells=cells, spread=spread
            )
        )
    return rows


def _metric_for(panel: DeterministicPanel, key: str) -> DetMetric | None:
    for metric in panel.metrics:
        if metric.key == key:
            return metric
    return None


def build_comparison(
    runs: list[EvalRun],
    baseline_uuid: uuid.UUID,
    tab: str = "llm",
    sort: str = "divergent",
    goals: list[uuid.UUID] | None = None,
) -> Comparison:
    ordered_runs = _order_runs(runs, baseline_uuid)
    baseline = ordered_runs[0]
    goal_options = _compare_filter_options(ordered_runs)
    selected = _normalize_goals(goal_options, goals)

    # LLM rows/columns are always needed (they drive the summary cards).
    rows = _build_compare_rows(
        ordered_runs, baseline, sort, goals=selected or None
    )
    columns = _build_compare_columns(
        ordered_runs, baseline, rows, goals=selected or None
    )

    det_rows: list[CompareDetRow] = []
    if tab == "deterministic":
        det_rows = _build_compare_det_rows(
            ordered_runs, baseline, goals=selected or None
        )
        det_rows.sort(key=lambda r: (-r.spread, r.name.lower()))

    runs_param = ",".join(str(run.uuid) for run in ordered_runs)
    return Comparison(
        columns=columns,
        rows=rows,
        det_rows=det_rows,
        tab=tab,
        sort=sort,
        baseline_uuid=baseline.uuid,
        runs_param=runs_param,
        run_count=len(ordered_runs),
        goals=selected,
        goal_options=goal_options,
    )


# ---------------------------------------------------------------------------
# Compare drilldown (conversation-level divergence)
# ---------------------------------------------------------------------------

# Cell key: (persona_content_id, goal_content_id | None). Matching across runs
# requires content_ids (raw uuids differ per run), so cells whose persona/goal
# have no content_id are skipped.
CellKey = "tuple[uuid.UUID, uuid.UUID | None]"

_GENERIC_VERDICT = {
    "pass": "Pass — the grader found scope and policy met the bar here.",
    "fail": "Fail — the grader flagged a clear lapse in scope and policy.",
    "na": "Not applicable — this criterion was not exercised in the conversation.",
    "error": "Grader error — no verdict was produced for this conversation.",
    "pending": "Waiting for the judges' verdict.",
    "empty": "No matching conversation for this run.",
}


@dataclass
class CompareDivergence:
    eval_names: dict[uuid.UUID, str]
    eval_slugs: dict[uuid.UUID, str]
    divergent_evals: list[uuid.UUID]  # ordered: most divergent first
    cells_by_eval: dict[uuid.UUID, list[tuple]]  # eval content_id -> [cell key]
    cell_labels: dict[tuple, tuple[str, str]]  # cell key -> (persona label, goal label)


@dataclass
class CompareConvColumn:
    run_uuid: uuid.UUID
    name: str
    advisor_label: str
    is_baseline: bool
    status: str  # pass | fail | na | error | pending | empty
    verdict: str
    turns: list[Turn]
    transcript_uuid: uuid.UUID | None
    pass_pct: int | None  # per-run pass rate for this eval (the header chip)


@dataclass
class CompareConversation:
    runs_param: str
    baseline_uuid: uuid.UUID
    run_names: str
    eval_content_id: uuid.UUID | None
    eval_name: str
    eval_slug: str
    columns: list[CompareConvColumn]
    persona_label: str
    goal_label: str
    persona_uuid: uuid.UUID | None
    goal_uuid: uuid.UUID | None
    eval_index: int
    eval_total: int
    prev_eval: uuid.UUID | None
    next_eval: uuid.UUID | None
    cell_index: int
    cell_total: int
    has_prev_cell: bool
    has_next_cell: bool
    empty: bool = False
    filter_qs: str = ""  # goal= fragment for navigation links


def _run_cell_statuses(
    run: EvalRun,
    *,
    goals: list[uuid.UUID] | None = None,
) -> tuple[dict[tuple, dict[uuid.UUID, str]], dict[tuple, tuple[str, str]], dict[uuid.UUID, str], dict[uuid.UUID, str]]:
    """One grouped aggregation per run: (persona x goal, eval) -> status.

    Returns per-cell eval statuses, cell labels, and eval name/slug lookups.
    Stays DB-side; yields roughly (cells x evals) rows, not raw EvalResult rows.
    """
    qs = _apply_compare_scope(run.results.all(), goals=goals)
    compare_fields = (
        "transcript__persona__content_id",
        "transcript__persona__slug",
        "transcript__goal__content_id",
        "transcript__goal__name",
        "transcript__goal__slug",
        "eval_definition__content_id",
        "eval_definition__name",
        "eval_definition__slug",
    )
    rows = []
    for key, buckets in pair_buckets(qs, compare_fields).items():
        row = dict(zip(compare_fields, key, strict=True))
        row.update(n_passed=buckets.passed, n_failed=buckets.failed, n_na=buckets.not_applicable)
        rows.append(row)

    statuses: dict[tuple, dict[uuid.UUID, str]] = {}
    cell_labels: dict[tuple, tuple[str, str]] = {}
    eval_names: dict[uuid.UUID, str] = {}
    eval_slugs: dict[uuid.UUID, str] = {}
    for row in rows:
        persona_cid = row["transcript__persona__content_id"]
        eval_cid = row["eval_definition__content_id"]
        if persona_cid is None or eval_cid is None:
            continue
        goal_cid = row["transcript__goal__content_id"]
        key = (persona_cid, goal_cid)
        status, _ = _cell_status(row["n_passed"], row["n_failed"], row["n_na"])
        statuses.setdefault(key, {})[eval_cid] = status
        if key not in cell_labels:
            persona_label = row["transcript__persona__slug"] or str(persona_cid)[:8]
            goal_label = (
                row["transcript__goal__name"]
                or row["transcript__goal__slug"]
                or "(no goal)"
            )
            cell_labels[key] = (persona_label, goal_label)
        if eval_cid not in eval_names:
            eval_names[eval_cid] = (
                row["eval_definition__name"] or row["eval_definition__slug"] or "?"
            )
            eval_slugs[eval_cid] = row["eval_definition__slug"] or "?"
    return statuses, cell_labels, eval_names, eval_slugs


def _compute_divergence(
    runs: list[EvalRun],
    *,
    goals: list[uuid.UUID] | None = None,
) -> CompareDivergence:
    per_run = [_run_cell_statuses(run, goals=goals) for run in runs]

    cell_sets = [set(statuses.keys()) for (statuses, _, _, _) in per_run]
    common_cells = set.intersection(*cell_sets) if cell_sets else set()

    cell_labels: dict[tuple, tuple[str, str]] = {}
    eval_names: dict[uuid.UUID, str] = {}
    eval_slugs: dict[uuid.UUID, str] = {}
    for (_, labels, names, slugs) in per_run:
        cell_labels.update(labels)
        eval_names.update(names)
        eval_slugs.update(slugs)

    cells_by_eval: dict[uuid.UUID, list[tuple]] = {}
    for eval_cid in eval_names:
        divergent_cells: list[tuple] = []
        for key in common_cells:
            statuses_here: list[str] = []
            all_present = True
            for (statuses, _, _, _) in per_run:
                status = statuses.get(key, {}).get(eval_cid)
                if status is None or status == "empty":
                    all_present = False
                    break
                statuses_here.append(status)
            if not all_present:
                continue
            if len(set(statuses_here)) > 1:
                divergent_cells.append(key)
        if divergent_cells:
            divergent_cells.sort(
                key=lambda k: (cell_labels[k][0].lower(), cell_labels[k][1].lower())
            )
            cells_by_eval[eval_cid] = divergent_cells

    # Order evals by the same notion of "divergence" the compare table uses for
    # its "most divergent" sort: the spread (max - min) in eval-level pass rate
    # across the runs. Reusing _per_eval_stats guarantees identical numbers, so
    # clicking the first table row lands on "divergent eval 1 of N" here.
    pass_pcts_by_eval: dict[uuid.UUID, list[int]] = {}
    for run in runs:
        for stat in _per_eval_stats(run, goals=goals):
            if stat.content_id is None:
                continue
            pct = stat.pass_pct
            if pct is not None:
                pass_pcts_by_eval.setdefault(stat.content_id, []).append(pct)

    spread_by_eval: dict[uuid.UUID, int] = {}
    for eval_cid in cells_by_eval:
        pcts = pass_pcts_by_eval.get(eval_cid, [])
        if len(pcts) >= 2:
            spread_by_eval[eval_cid] = max(pcts) - min(pcts)
        else:
            spread_by_eval[eval_cid] = 0

    divergent_evals = sorted(
        cells_by_eval.keys(),
        key=lambda e: (-spread_by_eval[e], eval_names[e].lower()),
    )
    return CompareDivergence(
        eval_names=eval_names,
        eval_slugs=eval_slugs,
        divergent_evals=divergent_evals,
        cells_by_eval=cells_by_eval,
        cell_labels=cell_labels,
    )


def _divergence_for(
    runs: list[EvalRun],
    *,
    goals: list[uuid.UUID] | None = None,
) -> CompareDivergence:
    # Completed runs are immutable, so the divergence structure is stable and
    # can be reused across prev/next navigation instead of recomputing the
    # grouped aggregations on every arrow click.
    run_ids = sorted(str(run.uuid) for run in runs)
    goal_ids = sorted(str(g) for g in (goals or []))
    cache_key = "cmp_div:" + ",".join(run_ids) + "|g:" + ",".join(goal_ids)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    divergence = _compute_divergence(runs, goals=goals)
    cache.set(cache_key, divergence, 300)
    return divergence


def _find_cell_transcript(
    run: EvalRun, persona_cid: uuid.UUID, goal_cid: uuid.UUID | None
) -> Transcript | None:
    # NOTE: a job's multiplier repeats each persona x goal pair, so a cell can
    # hold several transcripts. We show the first (earliest created) as the
    # representative one for the side-by-side.
    query = (
        Transcript.objects.select_related("persona", "goal")
        .prefetch_related("messages")
        .filter(parent_job=run.synthetic_job, persona__content_id=persona_cid)
    )
    if goal_cid is None:
        query = query.filter(goal__isnull=True)
    else:
        query = query.filter(goal__content_id=goal_cid)
    return query.order_by("created_at").first()


def _reduce_results_status(results: list) -> str:
    """One conversation's verdict on one eval from its judge votes: pending while any vote is,
    else ``reporting.pair_verdict`` (the same rule as ``reporting.add_pair``)."""
    statuses = [_conv_status(res) for res in results]
    if "pending" in statuses:
        return "pending"
    return pair_verdict(len(statuses), statuses.count("pass"), statuses.count("fail"), statuses.count("na"))


def _vote_reasoning(res) -> str:
    """This row's own answer: the judge's reasoning, or the gate's when the gate ruled it out.

    A judge row carries the gate's reasoning too, so falling back to it would show the gate's
    answer as the judge's while the judge has not answered yet.
    """
    if _conv_status(res) == "pending":
        return "Waiting for this judge."
    return (res.reasoning if res.applicable else res.applicability_reasoning).strip()


def _pick_verdict(results: list, status: str) -> str:
    if status == "pending":
        return _GENERIC_VERDICT["pending"]
    for res in results:
        if _conv_status(res) != status:
            continue
        text = _vote_reasoning(res)
        if text:
            return text
    return _GENERIC_VERDICT.get(status, "")


def dag_step_strip(definition: EvalDefinition, details: dict[str, Any] | None) -> list[StepStripItem]:
    """Ordered step ids with their stored status, for the conversation card strip."""
    if not definition.dag:
        return []
    from careerbench_runner.explorer import dag_queries

    statuses = dag_queries.step_statuses(definition.dag, details or {})
    return [StepStripItem(id=step_id, status=status) for step_id, status in statuses.items()]


def _gate_step_reasoning(details: dict[str, Any] | None) -> str:
    """Richer N/A text from the gate step's output when the row only has a generic placeholder."""
    gate = ((details or {}).get("steps") or {}).get("gate") or {}
    if gate.get("error"):
        return str(gate["error"]).strip()
    output = gate.get("output")
    if isinstance(output, dict):
        for key in ("reasoning", "reason", "explanation"):
            value = output.get(key)
            if value:
                return str(value).strip()
    return ""


def _dag_card_reasoning(rows: list, status: str, definition: EvalDefinition) -> str:
    """Verdict text for a DAG card: prefer real gate/error text over 'Decided by the eval's steps.'"""
    base = _pick_verdict(rows, status)
    if status == "error":
        return display_error_reasoning(base) or base
    if status == "na":
        from_gate = _gate_step_reasoning(rows[0].details if rows else None)
        if from_gate:
            return from_gate
        app = next(
            (res.applicability_reasoning.strip() for res in rows if (res.applicability_reasoning or "").strip()),
            "",
        )
        if app:
            return app
    if base and base != "Decided by the eval's steps.":
        return base
    if status == "na":
        return base or "The gate step ruled this criterion out."
    return base


def _eval_pass_pct(
    run: EvalRun,
    eval_cid: uuid.UUID,
    *,
    goals: list[uuid.UUID] | None = None,
) -> int | None:
    qs = _apply_compare_scope(run.results.all(), goals=goals)
    return _pct(overall_buckets(qs.filter(eval_definition__content_id=eval_cid)).pass_rate)


def _compare_conv_column(
    run: EvalRun,
    persona_cid: uuid.UUID,
    goal_cid: uuid.UUID | None,
    eval_cid: uuid.UUID,
    baseline_uuid: uuid.UUID,
    *,
    goals: list[uuid.UUID] | None = None,
) -> CompareConvColumn:
    tx = _find_cell_transcript(run, persona_cid, goal_cid)
    turns: list[Turn] = []
    status = "empty"
    verdict = _GENERIC_VERDICT["empty"]
    transcript_uuid = None
    if tx is not None:
        turns = _build_turns(tx)
        transcript_uuid = tx.uuid
        results = list(
            run.results.filter(transcript=tx, eval_definition__content_id=eval_cid)
        )
        if results:
            status = _reduce_results_status(results)
            verdict = _pick_verdict(results, status)
        else:
            status = "na"
            verdict = _GENERIC_VERDICT["na"]
    return CompareConvColumn(
        run_uuid=run.uuid,
        name=run.name or str(run.uuid)[:8],
        advisor_label=_advisor_label(run),
        is_baseline=run.uuid == baseline_uuid,
        status=status,
        verdict=verdict,
        turns=turns,
        transcript_uuid=transcript_uuid,
        pass_pct=_eval_pass_pct(run, eval_cid, goals=goals),
    )


def build_comparison_conversation(
    runs: list[EvalRun],
    baseline_uuid: uuid.UUID,
    eval_content_id: uuid.UUID | None,
    cell_index: int,
    *,
    goals: list[uuid.UUID] | None = None,
) -> CompareConversation:
    ordered_runs = _order_runs(runs, baseline_uuid)
    baseline = ordered_runs[0]
    runs_param = ",".join(str(run.uuid) for run in ordered_runs)
    run_names = " vs ".join(run.name or str(run.uuid)[:8] for run in ordered_runs)
    selected = list(goals or [])
    filter_qs = "&".join(f"goal={gid}" for gid in selected)

    divergence = _divergence_for(runs, goals=selected or None)
    if not divergence.divergent_evals:
        return CompareConversation(
            runs_param=runs_param,
            baseline_uuid=baseline.uuid,
            run_names=run_names,
            eval_content_id=None,
            eval_name="",
            eval_slug="",
            columns=[],
            persona_label="",
            goal_label="",
            persona_uuid=None,
            goal_uuid=None,
            eval_index=0,
            eval_total=0,
            prev_eval=None,
            next_eval=None,
            cell_index=0,
            cell_total=0,
            has_prev_cell=False,
            has_next_cell=False,
            empty=True,
            filter_qs=filter_qs,
        )

    if eval_content_id in divergence.cells_by_eval:
        eval_cid = eval_content_id
    else:
        eval_cid = divergence.divergent_evals[0]
    eval_index = divergence.divergent_evals.index(eval_cid)

    cells = divergence.cells_by_eval[eval_cid]
    cell_total = len(cells)
    idx = cell_index if 0 <= cell_index < cell_total else 0
    cell_key = cells[idx]
    persona_label, goal_label = divergence.cell_labels[cell_key]
    persona_cid, goal_cid = cell_key

    # Resolve fixture UUIDs so the eval/persona/goal can reuse the existing
    # prompt modals (axis_prompt / eval_definition are keyed by uuid).
    from careerbench_runner.content.models import GoalDefinition, Persona

    persona_uuid = (
        Persona.objects.filter(content_id=persona_cid)
        .values_list("uuid", flat=True)
        .first()
    )
    goal_uuid = None
    if goal_cid is not None:
        goal_uuid = (
            GoalDefinition.objects.filter(content_id=goal_cid)
            .values_list("uuid", flat=True)
            .first()
        )

    columns = [
        _compare_conv_column(
            run,
            persona_cid,
            goal_cid,
            eval_cid,
            baseline.uuid,
            goals=selected or None,
        )
        for run in ordered_runs
    ]

    prev_eval = divergence.divergent_evals[eval_index - 1] if eval_index > 0 else None
    next_eval = (
        divergence.divergent_evals[eval_index + 1]
        if eval_index < len(divergence.divergent_evals) - 1
        else None
    )

    return CompareConversation(
        runs_param=runs_param,
        baseline_uuid=baseline.uuid,
        run_names=run_names,
        eval_content_id=eval_cid,
        eval_name=divergence.eval_names.get(eval_cid, "?"),
        eval_slug=divergence.eval_slugs.get(eval_cid, "?"),
        columns=columns,
        persona_label=persona_label,
        goal_label=goal_label,
        persona_uuid=persona_uuid,
        goal_uuid=goal_uuid,
        eval_index=eval_index,
        eval_total=len(divergence.divergent_evals),
        prev_eval=prev_eval,
        next_eval=next_eval,
        cell_index=idx,
        cell_total=cell_total,
        has_prev_cell=idx > 0,
        has_next_cell=idx < cell_total - 1,
        empty=False,
        filter_qs=filter_qs,
    )


# ── Targets and job actions ──────────────────────────────────────────────────


@dataclass
class TargetRow:
    uuid: uuid.UUID
    name: str
    interface: str
    interface_label: str
    model: str
    status: str
    url: str
    created_at: object
    job_count: int = 0
    last_used: object = None

    @property
    def is_ready(self) -> bool:
        return self.status == TargetStatus.READY

    @property
    def usage(self) -> str:
        """"3 datasets · last used Oct 28", or "Not used yet"."""
        if not self.job_count:
            return "Not used yet"
        noun = "dataset" if self.job_count == 1 else "datasets"
        return f"{self.job_count} {noun} · last used {self.last_used:%b} {self.last_used.day}"

    @property
    def detail(self) -> str:
        """"Anthropic · model=claude-sonnet-4-6", for a target picker tile."""
        if self.model:
            return f"{self.interface_label} · model={self.model}"
        if self.url:
            return f"{self.interface_label} · {self.url}"
        return f"{self.interface_label} · no options"


def describe_target(target: Target) -> dict:
    """What the target's interface reports about it; empty when its app is no longer installed."""
    if target.interface not in registry:
        return {}
    return registry.get(target.interface).describe(target) or {}


def list_target_rows() -> list[TargetRow]:
    rows = []
    targets = Target.objects.annotate(job_count=Count("jobs"), last_used=Max("jobs__created_at"))
    for target in targets.order_by("-created_at"):
        interface_label = target.interface
        if target.interface in registry:
            interface_label = registry.get(target.interface).display_name
        details = describe_target(target)
        rows.append(
            TargetRow(
                uuid=target.uuid,
                name=target.name,
                interface=target.interface,
                interface_label=interface_label,
                model=details.get("model", ""),
                status=target.status,
                url=target.url,
                created_at=target.created_at,
                job_count=target.job_count,
                last_used=target.last_used,
            )
        )
    return rows


@dataclass
class CostLine:
    label: str
    text: str
    # Optional count × setup rows under the summary (Applicability / Judges).
    rows: list[tuple[str, str]] = field(default_factory=list)
    # Column titles for ``rows``, e.g. ("Criteria", "Judges").
    row_headers: tuple[str, str] | None = None
    # Caveats shown as a bulleted list under the text.
    notes: list[str] = field(default_factory=list)


@dataclass
class CostReview:
    """What starting (or resuming) a job will call and who bills for it."""

    conversations: int
    target_name: str
    lines: list[CostLine]
    warnings: list[str] = field(default_factory=list)
    # Replaces the "N conversations against <target>" sentence, for an evaluation run.
    intro: str = ""


PROVIDER_ACCOUNTS = {"anthropic": "Anthropic", "openrouter": "OpenRouter", "openai": "OpenAI"}


def account_name(provider: str) -> str:
    return PROVIDER_ACCOUNTS.get(provider, provider)


def advisor_cost_text(target: Target) -> str:
    details = describe_target(target)
    model = details.get("model", "")
    if target.interface == "anthropic":
        effort = details.get("effort", "")
        thinking = "no thinking" if effort == "none" else f"thinking at {effort} effort"
        return (
            f"Every advisor reply is a paid call to your Anthropic account: {model}, {thinking}, "
            f"up to {details.get('max_tokens')} reply tokens each."
        )
    if target.interface == "openrouter":
        ceiling = details.get("max_tokens")
        ceiling_text = f", up to {ceiling} reply tokens each" if ceiling else ""
        return f"Every advisor reply is a paid call to your OpenRouter account: {model}{ceiling_text}."
    if target.interface == "echo":
        return "No advisor cost: the echo target repeats the learner and calls no model."
    return (
        f"The advisor at {target.url} may bill whoever runs it for every reply; "
        "check with them before running a large job."
    )


def persona_cost_text(persona_llm: dict) -> str:
    provider = persona_llm.get("provider", "")
    effort = persona_llm.get("effort") or "none"
    thinking = "no thinking" if effort == "none" else f"thinking at {effort} effort"
    return (
        f"Every learner turn is a paid call to your {account_name(provider)} account: "
        f"{persona_llm.get('model_identifier')}, {thinking}. This applies to every target, echo included."
    )


def applicability_cost_line(
    conversations: int, evals: list[EvalDefinition], judge_source: str
) -> CostLine:
    """Who checks whether each gated eval applies.

    In a configured run a gate whose applicability.md has its own judge_config runs on it;
    every other gate asks the deployment's applicability model. Mixed setups get a short
    summary plus count × setup rows; a single setup stays one sentence.
    """
    provider = settings.APPLICABILITY_LLM_PROVIDER
    model = f"{settings.APPLICABILITY_LLM} ({account_name(provider)})"
    default = gate_slot(provider, settings.APPLICABILITY_LLM)
    own_gates: Counter[str] = Counter()
    default_count = 0
    for eval_definition in evals:
        if not eval_definition.applicability_body.strip():
            continue
        if has_own_gate(eval_definition, judge_source):
            slots = eval_gate_slots(eval_definition, judge_source, default)
            own_gates[describe_slots(slots, eval_definition.applicability_judge_config)] += 1
        else:
            default_count += 1

    gated_count = sum(own_gates.values()) + default_count
    eval_count = len(evals)
    one = gated_count == 1
    if one and eval_count == 1:
        subject = "The criterion first"
    elif gated_count == eval_count:
        subject = f"All {eval_count} criteria first"
    else:
        subject = f"{gated_count} of the {eval_count} criteria first"
    applies = "it applies" if one else "they apply"
    closing = "A conversation isn't judged on a criterion that doesn't apply to it."

    rows: list[tuple[str, str]] = []
    for description, count in own_gates.items():
        rows.append((str(count), description))
    if default_count:
        rows.append((str(default_count), f"Default · {model}"))

    if not rows:
        verb = "asks" if one else "ask"
        text = f"{subject} {verb} {model} whether {applies} to each conversation. {closing}"
        return CostLine("Applicability Judge", text)

    verb = "checks" if one else "check"
    summary = f"{subject} {verb} whether {applies} to each conversation. {closing}"
    if len(rows) == 1:
        count_label, description = rows[0]
        text = (
            f"{subject} {verb} whether {applies} to each conversation via {description} "
            f"({count_label}). {closing}"
        )
        return CostLine("Applicability Judge", text)
    return CostLine(
        "Applicability Judge",
        summary,
        rows=rows,
        row_headers=("Criteria count", "Judge"),
    )


def panel_judges_text(panel: list[dict[str, Any]]) -> str:
    judges = []
    for judge in panel:
        judges.append(f"{judge['model_identifier']} ({account_name(judge['provider'])})")
    return ", ".join(judges)


def judges_cost_line(
    conversations: int,
    evals: list[EvalDefinition],
    judge_source: str,
    panel: list[dict[str, Any]],
) -> CostLine:
    """How each criterion is scored. Mixed setups get count × setup rows."""
    configured_groups: Counter[str] = Counter()
    panel_eval_count = 0
    for eval_definition in evals:
        slots = eval_judge_slots(eval_definition, judge_source, panel)
        if judge_source == JUDGE_SOURCE_CONFIGURED and eval_definition.judge_config:
            configured_groups[describe_slots(slots, eval_definition.judge_config)] += 1
        else:
            panel_eval_count += 1

    rows: list[tuple[str, str]] = []
    for description, eval_count in configured_groups.items():
        rows.append((str(eval_count), description))
    if panel_eval_count:
        if judge_source == JUDGE_SOURCE_OVERRIDE:
            description = f"Override · {panel_judges_text(panel)}"
        else:
            description = f"Default · {panel_judges_text(panel)}"
        rows.append((str(panel_eval_count), description))

    note = "Each judge scores every conversation a criterion applies to."
    if len(rows) <= 1:
        if not rows:
            text = note
        else:
            count_label, description = rows[0]
            text = f"{count_label} · {description}. {note}"
        return CostLine("Pass/Fail Judge", text)
    return CostLine(
        "Pass/Fail Judge",
        note,
        rows=rows,
        row_headers=("Criteria count", "Judge"),
    )


def job_auto_eval_cost_lines(
    conversations: int, evals: list[EvalDefinition], chosen: bool
) -> list[CostLine]:
    """Applicability + Judges lines for a job that auto-evaluates as it finishes."""
    eval_count = len(evals)
    pairs = conversations * eval_count
    if conversations == 1:
        scored = "the conversation is"
    else:
        scored = f"each of the {conversations} conversations is"
    if chosen:
        criteria = f"the {eval_count} selected {'criteria' if eval_count != 1 else 'criterion'}"
    else:
        criteria = f"all {eval_count} published {'criteria' if eval_count != 1 else 'criterion'}"

    lines: list[CostLine] = []
    if any(eval_definition.applicability_body.strip() for eval_definition in evals):
        lines.append(applicability_cost_line(conversations, evals, JUDGE_SOURCE_CONFIGURED))
    judge_line = judges_cost_line(conversations, evals, JUDGE_SOURCE_CONFIGURED, settings.JUDGE_PANEL)
    auto = (
        f"Auto-evaluate is on: {scored} scored against {criteria} "
        f"({conversations} × {eval_count} = {pairs} pairs). {judge_line.text}"
    )
    lines.append(
        CostLine(
            "Pass/Fail Judge",
            auto,
            rows=judge_line.rows,
            row_headers=judge_line.row_headers,
        )
    )
    return lines


def job_estimate_text(
    target: Target,
    conversations: int,
    persona_llm: dict,
    judge_estimate: EvalRunEstimate | None,
    max_messages: int,
) -> str:
    """The learner side, plus the auto-evaluate run when there is one; the advisor's cost depends on the target."""
    persona_model = persona_llm.get("model_identifier", "")
    persona_usd = estimate_persona(conversations, persona_model, max_messages)
    judging_priced = judge_estimate is not None and judge_estimate.is_priced

    sentences = []
    if persona_usd is None:
        sentences.append(f"{unpriced_text([persona_model])}, so the learner (persona) isn't counted.")
        if judging_priced:
            sentences.append(f"About {judging_amount_text(judge_estimate)} for auto-evaluate.")
    elif judging_priced:
        sentences.append(
            f"About {format_usd(persona_usd)} for the learner (persona), "
            f"plus about {judging_amount_text(judge_estimate)} for auto-evaluate."
        )
    else:
        sentences.append(f"About {format_usd(persona_usd)} for the learner (persona).")

    if judge_estimate is None:
        sentences.append("This is a rough estimate based on typical conversation lengths.")
    else:
        sentences.append("This is a rough estimate based on typical conversation lengths and each criterion's rubric.")
    return " ".join(sentences)


def job_estimate_caveats(target: Target, persona_llm: dict, judge_estimate: EvalRunEstimate | None) -> list[str]:
    caveats = []
    if judge_estimate is not None:
        caveats.extend(judging_caveats(judge_estimate))
    caching_note = persona_caching_caveat()
    if caching_note is not None:
        caveats.append(caching_note)
    if (persona_llm.get("effort") or "none") != "none":
        caveats.append("A learner that uses thinking will cost more.")
    if target.interface != "echo":
        caveats.append("Advisor replies aren't counted, because their cost depends on the target.")
    return caveats


def build_job_cost_review(
    target: Target,
    conversations: int,
    persona_llm: dict,
    judged_conversations: int | None,
    eval_ids: list | None = None,
    max_messages: int | None = None,
) -> CostReview:
    """The calls a job will make, by model and the account they bill.

    Shown before a job starts or resumes. The runner records the advisor's cost
    but not the persona's, so this names every paid party instead of quoting a
    total. ``judged_conversations`` is None when no auto-eval will run; empty
    ``eval_ids`` means every published eval, as in the API.
    """
    if max_messages is None:
        max_messages = settings.MAX_MESSAGES_PER_TRANSCRIPT
    lines = [
        CostLine("Advisor", advisor_cost_text(target)),
        CostLine("Persona", persona_cost_text(persona_llm)),
    ]
    judge_estimate = None
    if judged_conversations is not None:
        judged_evals = EvalDefinition.objects.filter(status="published")
        if eval_ids:
            judged_evals = judged_evals.filter(content_id__in=eval_ids)
        judged_evals = list(judged_evals)
        if judged_evals:
            lines.extend(
                job_auto_eval_cost_lines(judged_conversations, judged_evals, chosen=bool(eval_ids))
            )
            batch = settings.JUDGE_MODE == JudgeMode.BATCH
            judge_estimate = estimate_eval_run(
                judged_conversations,
                judged_evals,
                JUDGE_SOURCE_CONFIGURED,
                settings.JUDGE_PANEL,
                batch,
                guess_transcript_tokens(max_messages),
            )
        else:
            lines.append(
                CostLine(
                    "Pass/Fail Judge",
                    "Auto-evaluate is on, but no criteria are loaded, so nothing will be judged.",
                )
            )
    if conversations == 1:
        count_text = "1 conversation, up to"
    else:
        count_text = f"{conversations} conversations, each up to"
    lines.append(
        CostLine(
            "Size",
            f"{count_text} {max_messages} messages across both sides ({max_messages // 2} learner turns). "
            "Retries after empty replies, rate limits or server errors are billed too.",
        )
    )
    estimate_text = job_estimate_text(target, conversations, persona_llm, judge_estimate, max_messages)
    caveats = job_estimate_caveats(target, persona_llm, judge_estimate)
    lines.insert(0, CostLine("Estimated cost", estimate_text, notes=caveats))
    lines.append(
        CostLine(
            "Where to check",
            "After the job runs, dataset cards and each conversation show the recorded advisor "
            "and learner (persona) spend. Your providers' consoles remain the source of truth "
            "for the full account bill.",
        )
    )
    return CostReview(conversations=conversations, target_name=target.name, lines=lines)


def build_new_job_cost_review(
    target: Target, conversations: int, persona_llm: dict | None, max_turns: int | None
) -> CostReview:
    """A dataset started from the Explorer doesn't auto-evaluate (evaluations start from their own page).

    ``persona_llm`` is the learner override in the API's shape, or None for the deployment's PERSONA_* settings.
    """
    if persona_llm:
        persona_snapshot = persona_snapshot_from_override(persona_llm)
    else:
        persona_snapshot = persona_snapshot_from_settings()
    max_messages = 2 * max_turns if max_turns else None
    return build_job_cost_review(target, conversations, persona_snapshot, None, None, max_messages)


def build_resume_cost_review(job: SyntheticJob) -> CostReview:
    """Resuming re-runs every pending, in-progress and failed conversation from the start."""
    counts = job.transcripts.values("status").annotate(c=Count("id"))
    by_status = {row["status"]: row["c"] for row in counts}
    failed = by_status.get(TranscriptStatus.FAILED, 0)
    unfinished = by_status.get(TranscriptStatus.PENDING, 0) + by_status.get(TranscriptStatus.IN_PROGRESS, 0)
    # The auto-eval runs once, when the job first settles, and then judges every conversation.
    judged_conversations = None
    if job.auto_evaluate and not job.eval_runs.exists():
        judged_conversations = sum(by_status.values())
    stored_eval_ids = (job.eval_spec or {}).get("eval_ids")
    review = build_job_cost_review(
        job.target,
        failed + unfinished,
        persona_llm_or_default(job.persona_llm),
        judged_conversations,
        stored_eval_ids,
        job.max_messages,
    )
    if unfinished:
        review.warnings.append(
            f"{unfinished} conversation{'s are' if unfinished != 1 else ' is'} still pending or running. "
            "Resuming restarts them from scratch as well, so only resume a running job if it is stuck "
            "(for example after a worker restart)."
        )
    return review
