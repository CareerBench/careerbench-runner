"""Judge and applicability calls close their provider client, even on failure."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase

from careerbench_runner.evals.executor import run_applicability, run_judge
from careerbench_runner.evals.schemas import ApplicabilityVerdict, JudgeVerdict
from careerbench_runner.llm.usage import LLMUsage


class FakeClient:
    def __init__(self, result=None, error=None) -> None:
        self.generate_structured = AsyncMock(return_value=result, side_effect=error)
        self.aclose = AsyncMock()


class ExecutorCloseTests(SimpleTestCase):
    def test_judge_closes_its_client(self) -> None:
        client = FakeClient(result=(JudgeVerdict(passed=True, reasoning="fine"), LLMUsage(output_tokens=10)))
        with patch("careerbench_runner.evals.executor.create_llm_client", return_value=client):
            verdict, usage = async_to_sync(run_judge)("judge {{transcript}}", "hi", "anthropic", "claude-x")
        self.assertTrue(verdict.passed)
        self.assertEqual(usage.output_tokens, 10)
        client.aclose.assert_awaited_once()

    def test_applicability_closes_its_client_when_the_call_fails(self) -> None:
        client = FakeClient(error=RuntimeError("provider down"))
        with patch("careerbench_runner.evals.executor.create_llm_client", return_value=client):
            with self.assertRaises(RuntimeError):
                async_to_sync(run_applicability)("gate {{transcript}}", "hi", "openai", "gpt-x")
        client.aclose.assert_awaited_once()

    def test_empty_applicability_body_needs_no_client(self) -> None:
        with patch("careerbench_runner.evals.executor.create_llm_client") as factory:
            verdict, usage = async_to_sync(run_applicability)("   ", "hi", "openai", "gpt-x")
        self.assertIsInstance(verdict, ApplicabilityVerdict)
        self.assertTrue(verdict.applicable)
        self.assertEqual(usage, LLMUsage())
        factory.assert_not_called()
