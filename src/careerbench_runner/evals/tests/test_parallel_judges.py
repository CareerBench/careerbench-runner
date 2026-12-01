"""Parallel judge calls must not touch the ORM from the event loop."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from django.core.exceptions import SynchronousOnlyOperation
from django.test import SimpleTestCase

from careerbench_runner.evals.schemas import JudgeVerdict
from careerbench_runner.evals.services import EvalPairExecutor, write_judge_outcome
from careerbench_runner.llm.usage import LLMUsage


class _ColdRun:
    """Parent run that can be read from sync code and not from the event loop."""

    judges = [{"provider": "anthropic", "model_identifier": "claude-opus-4-6"}]

    def __getattribute__(self, name: str):
        if name == "judges":
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return object.__getattribute__(self, name)
            raise SynchronousOnlyOperation("You cannot call this from an async context - use a thread or sync_to_async.")
        return object.__getattribute__(self, name)


class _Row:
    def __init__(self) -> None:
        self.judge_provider = "anthropic"
        self.judge_model = "claude-opus-4-6"
        self.effort = ""
        self.eval_definition = SimpleNamespace(judge_body="grade")
        self.eval_run = _ColdRun()


class ParallelJudgeTests(SimpleTestCase):
    def test_effort_is_read_before_the_event_loop(self) -> None:
        seen: dict[str, str | None] = {}

        async def fake_run_judge(body, transcript, provider, model, effort):
            seen["effort"] = effort
            return JudgeVerdict(passed=True, reasoning="ok"), LLMUsage()

        with (
            patch("careerbench_runner.evals.services.run_judge", fake_run_judge),
            patch("careerbench_runner.evals.services.write_judge_outcome") as write,
        ):
            EvalPairExecutor._run_judges_parallel([_Row()], "transcript")

        self.assertIsNone(seen["effort"])
        write.assert_called_once()
        outcome = write.call_args.args[1]
        self.assertIsInstance(outcome, tuple)
        self.assertIsInstance(outcome[0], JudgeVerdict)


class FailedJudgeRowTests(SimpleTestCase):
    def test_a_failed_judge_row_keeps_the_error_message(self) -> None:
        row = SimpleNamespace(pk=7, uuid="r-7", judge_provider="openai", judge_model="gpt-6.1-sol")
        with patch("careerbench_runner.evals.services.EvalResult") as model, self.assertLogs(level="ERROR"):
            write_judge_outcome(row, ValueError("400: unsupported parameter temperature"))

        update = model.objects.filter.return_value.update
        update.assert_called_once()
        self.assertTrue(update.call_args.kwargs["error"])
        self.assertEqual(
            update.call_args.kwargs["reasoning"],
            "Judge call or parse failed: 400: unsupported parameter temperature",
        )
