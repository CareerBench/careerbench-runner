"""Build applicability-aware Markdown reports for EvalRun(s)."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from django.db.models import Count, Q, QuerySet

from careerbench_runner.core.admin import parse_uuid
from careerbench_runner.jobs.enums import EvalResultStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun

SAMPLE_CAP = 20
REASONING_SNIPPET = 180


@dataclass
class BucketCounts:
    passed: int = 0
    failed: int = 0
    not_applicable: int = 0
    errors: int = 0
    tasks_total: int = 0
    tasks_pending: int = 0
    tasks_completed: int = 0

    @property
    def judged(self) -> int:
        return self.passed + self.failed

    @property
    def pass_rate(self) -> float | None:
        if self.judged == 0:
            return None
        return self.passed / self.judged

    @property
    def applicability_rate(self) -> float | None:
        terminal = self.tasks_total - self.tasks_pending
        if terminal <= 0:
            return None
        return 1.0 - (self.not_applicable / terminal)


@dataclass
class EvalSlugStats:
    slug: str
    buckets: BucketCounts


@dataclass
class SampleRow:
    slug: str
    transcript_uuid: uuid.UUID
    kind: str  # failed | error
    judge: str
    reasoning: str


@dataclass
class RunStats:
    run: EvalRun
    buckets: BucketCounts
    by_eval: list[EvalSlugStats] = field(default_factory=list)
    samples: list[SampleRow] = field(default_factory=list)

    @property
    def label(self) -> str:
        judges = run_judges_label(self.run)
        return f"pk={self.run.pk} · {self.run.name} · {judges}"


def run_judges_label(run: EvalRun) -> str:
    judges = run.judges or []
    if not judges:
        return "no-judges"
    parts = [
        f"{j.get('provider', '?')}/{j.get('model_identifier', '?')}" for j in judges
    ]
    panel = ", ".join(parts)
    if run.eval_judges:
        return f"each eval's own judges (others: {panel})"
    return panel


def run_gates_label(run: EvalRun) -> str:
    model = run.applicability_model or "—"
    if run.gate_slots:
        return f"each eval's own gate judges (others: {model})"
    return model


def select_runs(run_ids: list[str] | None = None) -> QuerySet[EvalRun]:
    """Return EvalRuns ordered by pk. Empty run_ids → all runs."""
    qs = EvalRun.objects.select_related("synthetic_job").order_by("pk")
    if not run_ids:
        return qs

    pks: list[int] = []
    uuids: list[uuid.UUID] = []
    for raw in run_ids:
        uid = parse_uuid(raw)
        if uid is not None:
            uuids.append(uid)
            continue
        try:
            pks.append(int(raw))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid --run value: {raw!r}") from exc

    return qs.filter(Q(pk__in=pks) | Q(uuid__in=uuids)).distinct()


# One conversation × eval pair has one row per judge vote (a not-applicable pair has one row
# and no judge). Counting is per pair: these count the pair's rows, and add_pair turns them
# into the pair's single verdict.
PAIR_FIELDS = ("eval_run_id", "transcript_id", "eval_definition_id")
PAIR_VOTE_ANNOTATIONS = dict(
    vote_rows=Count("id"),
    vote_pending=Count(
        "id", filter=Q(status__in=[EvalResultStatus.PENDING, EvalResultStatus.IN_PROGRESS])
    ),
    vote_completed=Count("id", filter=Q(status=EvalResultStatus.COMPLETED)),
    vote_pass=Count("id", filter=Q(applicable=True, passed=True, error=False)),
    vote_fail=Count("id", filter=Q(applicable=True, passed=False, error=False)),
    vote_not_applicable=Count("id", filter=Q(applicable=False)),
)


def pair_verdict(votes: int, passes: int, fails: int, not_applicable: int) -> str:
    """One finished pair's verdict from its votes: ``na``, ``error``, ``pass`` or ``fail``.

    Every row not applicable: na. Otherwise more passing than failing votes is a pass, anything
    else (ties included) a fail, and a pair with no valid vote at all (every judge errored) an
    error. The one rule behind the pass rates, the report and every Explorer page.
    """
    if not_applicable == votes:
        return "na"
    if passes + fails == 0:
        return "error"
    return "pass" if passes > fails else "fail"


VERDICT_BUCKET = {"na": "not_applicable", "error": "errors", "pass": "passed", "fail": "failed"}


def add_pair(buckets: BucketCounts, votes: dict) -> None:
    """Count one pair into ``buckets``: pending while any vote is, else by ``pair_verdict``."""
    buckets.tasks_total += 1
    if votes["vote_pending"]:
        buckets.tasks_pending += 1
        return
    if votes["vote_completed"]:
        buckets.tasks_completed += 1
    verdict = pair_verdict(votes["vote_rows"], votes["vote_pass"], votes["vote_fail"], votes["vote_not_applicable"])
    field = VERDICT_BUCKET[verdict]
    setattr(buckets, field, getattr(buckets, field) + 1)


def pair_buckets(qs: QuerySet[EvalResult], group_fields: tuple[str, ...] = ()) -> dict[tuple, BucketCounts]:
    """Pair-level counts per group. ``group_fields`` must be fixed within a pair
    (anything reached through the run, the transcript or the eval)."""
    rows = (
        qs.order_by()
        .values(*group_fields, *PAIR_FIELDS)
        .annotate(**PAIR_VOTE_ANNOTATIONS)
    )
    grouped: dict[tuple, BucketCounts] = {}
    for row in rows:
        key = tuple(row[name] for name in group_fields)
        if key not in grouped:
            grouped[key] = BucketCounts()
        add_pair(grouped[key], row)
    return grouped


def overall_buckets(qs: QuerySet[EvalResult]) -> BucketCounts:
    grouped = pair_buckets(qs)
    return grouped.get((), BucketCounts())


def _aggregate_buckets(qs: QuerySet[EvalResult]) -> BucketCounts:
    return overall_buckets(qs)


def _fmt_rate(rate: float | None) -> str:
    if rate is None:
        return "—"
    return f"{rate * 100:.1f}%"


def _snippet(text: str, limit: int = REASONING_SNIPPET) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def build_run_stats(run: EvalRun, sample_cap: int = SAMPLE_CAP) -> RunStats:
    results = run.results.all()
    buckets = _aggregate_buckets(results)

    by_slug = pair_buckets(results, ("eval_definition__slug",))
    by_eval = []
    for (slug,), slug_buckets in sorted(by_slug.items(), key=lambda item: item[0][0] or ""):
        by_eval.append(EvalSlugStats(slug=slug or "?", buckets=slug_buckets))

    sample_qs = (
        results.filter(
            Q(error=True)
            | Q(status=EvalResultStatus.FAILED)
            | Q(applicable=True, passed=False, error=False)
        )
        .select_related("eval_definition", "transcript")
        .order_by("eval_definition__slug", "pk")[:sample_cap]
    )
    samples: list[SampleRow] = []
    for row in sample_qs:
        if row.error or row.status == EvalResultStatus.FAILED:
            kind = "error"
            reasoning = row.reasoning or row.applicability_reasoning
        else:
            kind = "failed"
            reasoning = row.reasoning or row.applicability_reasoning
        judge = ""
        if row.judge_provider or row.judge_model:
            judge = f"{row.judge_provider}/{row.judge_model}".strip("/")
        samples.append(
            SampleRow(
                slug=row.eval_definition.slug,
                transcript_uuid=row.transcript.uuid,
                kind=kind,
                judge=judge,
                reasoning=_snippet(reasoning),
            )
        )

    return RunStats(run=run, buckets=buckets, by_eval=by_eval, samples=samples)


def _md_table(headers: list[str], rows: list[list[str]]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _render_run_section(stats: RunStats) -> str:
    run = stats.run
    b = stats.buckets
    judges = run_judges_label(run)
    job = run.synthetic_job
    lines = [
        f"## Run pk={run.pk}: {run.name}",
        "",
        f"- **UUID:** `{run.uuid}`",
        f"- **Status:** {run.status}",
        f"- **Synthetic job:** `{job.uuid}` ({job.name})",
        f"- **Judges:** {judges}",
        f"- **Applicability model:** {run_gates_label(run)}",
        f"- **Commit hash:** `{run.commit_hash or '—'}`",
        f"- **Created:** {run.created_at.isoformat() if run.created_at else '—'}",
        f"- **Completed:** {run.completed_at.isoformat() if run.completed_at else '—'}",
        "",
        "### Headline totals",
        "",
        _md_table(
            [
                "tasks",
                "pending",
                "completed",
                "passed",
                "failed",
                "n/a",
                "errors",
                "pass rate",
                "applicability",
            ],
            [
                [
                    str(b.tasks_total),
                    str(b.tasks_pending),
                    str(b.tasks_completed),
                    str(b.passed),
                    str(b.failed),
                    str(b.not_applicable),
                    str(b.errors),
                    _fmt_rate(b.pass_rate),
                    _fmt_rate(b.applicability_rate),
                ]
            ],
        ),
        "",
        "### Per-eval breakdown",
        "",
    ]
    if stats.by_eval:
        lines.append(
            _md_table(
                [
                    "eval",
                    "passed",
                    "failed",
                    "n/a",
                    "errors",
                    "pass rate",
                    "applicability",
                    "total",
                ],
                [
                    [
                        s.slug,
                        str(s.buckets.passed),
                        str(s.buckets.failed),
                        str(s.buckets.not_applicable),
                        str(s.buckets.errors),
                        _fmt_rate(s.buckets.pass_rate),
                        _fmt_rate(s.buckets.applicability_rate),
                        str(s.buckets.tasks_total),
                    ]
                    for s in stats.by_eval
                ],
            )
        )
    else:
        lines.append("_No results._")

    lines.extend(["", "### Fail / error samples", ""])
    if stats.samples:
        lines.append(
            _md_table(
                ["kind", "eval", "transcript", "judge", "reasoning"],
                [
                    [
                        s.kind,
                        s.slug,
                        f"`{s.transcript_uuid}`",
                        s.judge or "—",
                        s.reasoning.replace("|", "\\|") or "—",
                    ]
                    for s in stats.samples
                ],
            )
        )
        if b.failed + b.errors > SAMPLE_CAP:
            lines.append("")
            lines.append(
                f"_Showing first {SAMPLE_CAP} of "
                f"{b.failed + b.errors} fail/error rows._"
            )
    else:
        lines.append("_None._")

    lines.append("")
    return "\n".join(lines)


def _render_comparison(all_stats: list[RunStats]) -> str:
    if len(all_stats) < 2:
        return ""

    slugs = sorted({s.slug for rs in all_stats for s in rs.by_eval})
    col_headers = ["eval"]
    for rs in all_stats:
        short = f"pk={rs.run.pk}"
        col_headers.append(f"{short} pass%")
        col_headers.append(f"{short} n/a")

    lookup = {
        (rs.run.pk, s.slug): s.buckets for rs in all_stats for s in rs.by_eval
    }
    rows: list[list[str]] = []
    for slug in slugs:
        row = [slug]
        for rs in all_stats:
            buckets = lookup.get((rs.run.pk, slug))
            if buckets is None:
                row.extend(["—", "—"])
            else:
                row.append(_fmt_rate(buckets.pass_rate))
                row.append(str(buckets.not_applicable))
        rows.append(row)

    # Headline comparison row
    headline = ["**(all evals)**"]
    for rs in all_stats:
        headline.append(_fmt_rate(rs.buckets.pass_rate))
        headline.append(str(rs.buckets.not_applicable))
    rows.insert(0, headline)

    lines = [
        "## Cross-run comparison",
        "",
        "Pass rate = passed / (passed + failed). N/A and errors excluded from the denominator.",
        "",
        _md_table(col_headers, rows),
        "",
    ]
    return "\n".join(lines)


def render_markdown(all_stats: list[RunStats], generated_at: datetime | None = None) -> str:
    """Render a full Markdown report for one or more runs."""
    when = (generated_at or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = [
        "# Eval report",
        "",
        f"Generated: {when}",
        f"Runs included: {len(all_stats)}",
        "",
    ]
    if not all_stats:
        lines.append("_No eval runs matched._")
        lines.append("")
        return "\n".join(lines)

    lines.append("## Summary")
    lines.append("")
    lines.append(
        _md_table(
            [
                "pk",
                "name",
                "status",
                "judges",
                "passed",
                "failed",
                "n/a",
                "errors",
                "pass rate",
            ],
            [
                [
                    str(rs.run.pk),
                    rs.run.name,
                    rs.run.status,
                    run_judges_label(rs.run),
                    str(rs.buckets.passed),
                    str(rs.buckets.failed),
                    str(rs.buckets.not_applicable),
                    str(rs.buckets.errors),
                    _fmt_rate(rs.buckets.pass_rate),
                ]
                for rs in all_stats
            ],
        )
    )
    lines.append("")

    comparison = _render_comparison(all_stats)
    if comparison:
        lines.append(comparison)

    for rs in all_stats:
        lines.append(_render_run_section(rs))

    return "\n".join(lines).rstrip() + "\n"


def build_report(run_ids: list[str] | None = None) -> tuple[list[RunStats], str]:
    """Select runs, aggregate, and render Markdown. Raises ValueError on bad ids."""
    # Validate each --run id up front so typos fail loudly.
    if run_ids:
        for raw in run_ids:
            uid = parse_uuid(raw)
            if uid is not None:
                if not EvalRun.objects.filter(uuid=uid).exists():
                    raise ValueError(f"Unknown eval run UUID: {raw}")
                continue
            try:
                pk = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid --run value: {raw!r}") from exc
            if not EvalRun.objects.filter(pk=pk).exists():
                raise ValueError(f"Unknown eval run pk: {raw}")

    runs = list(select_runs(run_ids))
    stats = [build_run_stats(run) for run in runs]
    return stats, render_markdown(stats)
