"""Generate an applicability-aware Markdown report for EvalRun(s)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from careerbench_runner.evals.reporting import build_report


class Command(BaseCommand):
    help = (
        "Write a Markdown eval report (headline totals, per-eval breakdown, "
        "fail/error samples, and cross-run comparison when multiple runs)."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--run",
            action="append",
            dest="runs",
            default=None,
            help="EvalRun pk or UUID (repeatable). Default: all runs.",
        )
        parser.add_argument(
            "--output",
            type=str,
            default="",
            help="Output Markdown path. Default: reports/eval-report-<timestamp>.md",
        )

    def handle(self, *args, **options) -> None:
        runs = options.get("runs")
        output = (options.get("output") or "").strip()

        try:
            stats, markdown = build_report(runs)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        if output:
            path = Path(output)
        else:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            path = Path("reports") / f"eval-report-{stamp}.md"

        if not path.is_absolute():
            # Prefer writing under the compose project root when cwd is /app.
            path = Path.cwd() / path

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(markdown, encoding="utf-8")

        self.stdout.write(
            self.style.SUCCESS(
                f"Wrote report for {len(stats)} run(s) → {path}"
            )
        )
