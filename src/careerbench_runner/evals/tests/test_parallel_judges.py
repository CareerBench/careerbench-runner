"""Parallel judge calls must not touch the ORM from the event loop."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from django.core.exceptions import SynchronousOnlyOperation
from django.test import SimpleTestCase

from careerbench_runner.evals.schemas import JudgeVerdict
from careerbench_runner.evals.services import EvalPairExecutor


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
        self.eval_definition = SimpleNamespace(judge_body="grade", judge_tools=[], output_schema=None)
        self.eval_run = _ColdRun()


class ParallelJudgeTests(SimpleTestCase):
    def test_effort_is_read_before_the_event_loop(self) -> None:
        seen: dict[str, str | None] = {}

        async def fake_run_judge(body, transcript, provider, model, effort, tools, schema):
            seen["effort"] = effort
            return JudgeVerdict(passed=True, reasoning="ok")

        with (
            patch("careerbench_runner.evals.services.run_judge", fake_run_judge),
            patch("careerbench_runner.evals.services.write_judge_outcome") as write,
        ):
            EvalPairExecutor._run_judges_parallel([_Row()], "transcript")

        self.assertIsNone(seen["effort"])
        write.assert_called_once()
        self.assertIsInstance(write.call_args.args[1], JudgeVerdict)
