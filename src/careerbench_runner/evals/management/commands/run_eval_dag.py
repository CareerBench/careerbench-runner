"""Run an eval declared as steps on one stored conversation and print every step; writes nothing.

    manage.py run_eval_dag <eval slug> --transcript <uuid> [--until <step>] [--model anthropic/<model>]

The inner loop for eval authors: change a prompt, a decision file or a function, load the
content, run it on a conversation, read what each step received and returned.
"""
from __future__ import annotations

import json

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.evals.dag.executor import RAN, run_steps, verdict
from careerbench_runner.evals.dag.spec import SpecError, parse_spec
from careerbench_runner.evals.dag.steps import Slot
from careerbench_runner.evals.judges import judge_from_model, number_votes, slots_from_judge_config
from careerbench_runner.evals.transcript import format_transcript
from careerbench_runner.jobs.models import Transcript


class Command(BaseCommand):
    help = "Run an eval declared as steps (eval.yml) on one conversation and print each step; writes nothing."

    def add_arguments(self, parser):
        parser.add_argument("slug", help="The eval's folder slug")
        parser.add_argument("--transcript", required=True, help="UUID of a stored conversation")
        parser.add_argument("--until", help="Stop after this step (and the steps it needs)")
        parser.add_argument("--model", help="The judge slot's model for llm steps without one, e.g. anthropic/claude-opus-5-5")

    def handle(self, *args, **options):
        eval_definition = EvalDefinition.objects.filter(slug=options["slug"]).first()
        if eval_definition is None or not eval_definition.dag:
            raise CommandError(f"no eval declared as steps with slug {options['slug']!r}; run load_content first")
        try:
            spec = parse_spec(eval_definition.dag)
        except SpecError as exc:
            raise CommandError(str(exc)) from exc
        transcript = Transcript.objects.filter(uuid=options["transcript"]).first()
        if transcript is None:
            raise CommandError(f"no conversation {options['transcript']}")

        if options["model"]:
            slot_spec = judge_from_model(options["model"], None)
        elif eval_definition.judge_config:
            slot_spec = slots_from_judge_config(eval_definition.judge_config)[0]
        else:
            slot_spec = number_votes(settings.JUDGE_PANEL)[0]
        slot = Slot(provider=slot_spec["provider"], model=slot_spec["model_identifier"], effort=slot_spec.get("effort"))

        step_ids = list(spec.steps)
        if options["until"]:
            if options["until"] not in spec.steps:
                raise CommandError(f"no step {options['until']!r}; steps: {', '.join(spec.steps)}")
            wanted = spec.ancestors[options["until"]] | {options["until"]}
            step_ids = [step_id for step_id in spec.steps if step_id in wanted]

        context = {"transcript": format_transcript(transcript), "steps": {}}
        runs: dict = {}
        async_to_sync(run_steps)(spec, step_ids, context, runs, slot, eval_definition.content_hash)
        for step_id in step_ids:
            run = runs.get(step_id)
            if run is None:
                self.stdout.write(f"── {step_id}: not run (an earlier step failed)")
                continue
            self.stdout.write(f"── {step_id} · {run.type} · {run.status}" + (f" · {run.model}" if run.model else ""))
            if run.usage:
                self.stdout.write(f"   tokens: {run.usage}")
            if run.status == RAN:
                self.stdout.write(json.dumps(run.output, indent=2, ensure_ascii=False))
            elif run.error:
                self.stdout.write(self.style.ERROR(run.error))
            for call in run.tool_calls:
                self.stdout.write(f"   tool call: {call['tool']}({json.dumps(call['input'], ensure_ascii=False)})")
        if not options["until"]:
            outcome = verdict(spec, context, runs)
            status = "N/A" if not outcome.applicable else ("ERROR" if outcome.error else ("PASS" if outcome.passed else "FAIL"))
            self.stdout.write(self.style.SUCCESS(f"verdict: {status} · {outcome.reasoning}"))
