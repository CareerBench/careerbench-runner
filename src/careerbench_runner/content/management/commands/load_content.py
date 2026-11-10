"""Management command to sync eval-persona-goal-content fixtures."""
from __future__ import annotations

from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from careerbench_runner.content.loader import ContentLoader

class Command(BaseCommand):
    help = "Load evals, goals and personas (published and proposed) and their labels from a content-repo checkout"

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "path",
            type=str,
            help="Path to eval-persona-goal-content checkout",
        )

    def handle(self, *args, **options) -> None:
        root = Path(options["path"])
        if not root.is_dir():
            raise CommandError(f"Not a directory: {root}")
        loader = ContentLoader(root)
        result = loader.load()
        self.stdout.write(self.style.SUCCESS(f"content commit: {result.commit} (branch {result.branch})"))
        for label, counts in (
            ("evals", result.evals),
            ("goals", result.goals),
            ("personas", result.personas),
        ):
            self.stdout.write(
                f"  {label}: created={counts.created} updated={counts.updated} "
                f"skipped={counts.skipped} errors={len(counts.errors)}"
            )
            for err in counts.errors:
                self.stdout.write(self.style.ERROR(f"    {err}"))
            for warning in counts.warnings:
                self.stdout.write(self.style.WARNING(f"    {warning}"))
        total_errors = (
            len(result.evals.errors)
            + len(result.goals.errors)
            + len(result.personas.errors)
        )
        if total_errors:
            raise CommandError(f"Finished with {total_errors} error(s)")
