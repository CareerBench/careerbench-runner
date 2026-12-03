"""Run the O@W notebook-style agentic judge on stored CareerBench transcripts.

    manage.py run_oaw_notebook_eval --run-name oaw-jupyter-disputed-9 \\
      --transcript-ids 732d199a-...,e717bbd4-... --max-workers 1

Writes Testing_Results/<run>/{inputs,conversations/<uuid>/{verdict,mcp_calls,steps,blocks,usage},results.csv}.
"""
from __future__ import annotations

import csv
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from careerbench_runner.evals.oaw_notebook_judge import (
    DEFAULT_EFFORT,
    DEFAULT_JUDGE_MODEL,
    DISPUTED_TRANSCRIPT_IDS,
    coach_user_transcript,
    default_results_dir,
    default_rubric_path,
    run_batch,
)
from careerbench_runner.jobs.models import Transcript


class Command(BaseCommand):
    help = "Run the O@W notebook agentic judge on transcript UUIDs and write step-audit artifacts."

    def add_arguments(self, parser):
        parser.add_argument("--run-name", required=True, help="Folder name under Testing_Results/")
        parser.add_argument(
            "--transcript-ids",
            help="Comma-separated transcript UUIDs (default: the 9 disputed Industry cases)",
        )
        parser.add_argument(
            "--transcript-ids-file",
            help="Text file with one UUID per line (overrides --transcript-ids)",
        )
        parser.add_argument("--max-workers", type=int, default=1, help="Parallel judges (default 1)")
        parser.add_argument("--rerun", action="store_true", help="Re-judge even if verdict.json exists")
        parser.add_argument(
            "--out-dir",
            type=Path,
            help=f"Parent of the run folder (default: {default_results_dir()})",
        )
        parser.add_argument("--model", default=DEFAULT_JUDGE_MODEL, help="Anthropic model id")
        parser.add_argument("--effort", default=DEFAULT_EFFORT, help="output_config.effort")
        parser.add_argument(
            "--rubric",
            type=Path,
            help=f"Path to Rubric.md (default: {default_rubric_path()})",
        )

    def handle(self, *args, **options):
        ids = self._parse_ids(options)
        if not ids:
            raise CommandError("no transcript IDs given")

        conversations: list[tuple[str, str]] = []
        missing = []
        for transcript_id in ids:
            transcript = Transcript.objects.filter(uuid=transcript_id).first()
            if transcript is None:
                missing.append(transcript_id)
                continue
            text = coach_user_transcript(transcript)
            if not text.strip():
                raise CommandError(f"transcript {transcript_id} has no learner/advisor messages")
            conversations.append((str(transcript.uuid), text))
        if missing:
            raise CommandError(f"transcripts not found: {', '.join(missing)}")

        out_dir = options["out_dir"] or default_results_dir()
        self.stdout.write(
            f"judging {len(conversations)} transcript(s) → {out_dir / options['run_name']} "
            f"(model={options['model']}, effort={options['effort']}, workers={options['max_workers']})"
        )
        try:
            run_dir = run_batch(
                run_name=options["run_name"],
                conversations=conversations,
                out_dir=out_dir,
                max_workers=options["max_workers"],
                rerun=options["rerun"],
                judge_model=options["model"],
                effort=options["effort"],
                rubric_path=options["rubric"],
            )
        except Exception as exc:
            raise CommandError(str(exc)) from exc

        self._write_index(run_dir, conversations)
        self.stdout.write(self.style.SUCCESS(f"wrote {run_dir}"))
        results = run_dir / "results.csv"
        if results.exists():
            self.stdout.write(results.read_text(encoding="utf-8"))

    def _parse_ids(self, options) -> list[str]:
        if options["transcript_ids_file"]:
            path = Path(options["transcript_ids_file"])
            if not path.is_file():
                raise CommandError(f"no file {path}")
            ids = []
            for line in path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    ids.append(stripped)
            return ids
        if options["transcript_ids"]:
            return [part.strip() for part in options["transcript_ids"].split(",") if part.strip()]
        return list(DISPUTED_TRANSCRIPT_IDS)

    def _write_index(self, run_dir: Path, conversations: list[tuple[str, str]]) -> None:
        index_path = run_dir / "inputs" / "index.csv"
        with index_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=["conversation_id", "input_path", "n_chars"])
            writer.writeheader()
            for conversation_id, text in conversations:
                writer.writerow({
                    "conversation_id": conversation_id,
                    "input_path": f"inputs/{conversation_id}.txt",
                    "n_chars": len(text),
                })
