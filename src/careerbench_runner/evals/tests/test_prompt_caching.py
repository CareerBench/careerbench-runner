"""Prompt caching of eval rubrics: the prompt split, the kill switch, and cache-write pricing."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, TestCase, override_settings

from careerbench_runner.evals.executor import run_judge
from careerbench_runner.evals.schemas import JudgeVerdict
from careerbench_runner.evals.token_updates import cost_for_usage, stage_usage_updates
from careerbench_runner.evals.transcript import cache_prefix_chars, inject_transcript, split_transcript_prompt
from careerbench_runner.explorer.tests.test_explorer import ExplorerFixtureMixin
from careerbench_runner.jobs.models import EvalResult
from careerbench_runner.llm.usage import LLMUsage


def old_inject_transcript(prompt: str, transcript: str) -> str:
    if "{{transcript}}" in prompt:
        return prompt.replace("{{transcript}}", transcript)
    return f"{prompt.rstrip()}\n\n{transcript}"


class SplitTranscriptPromptTests(SimpleTestCase):
    def test_prefix_and_suffix_rebuild_the_old_prompt_exactly(self) -> None:
        bodies = {
            "at the end": "Rubric text.\n\n{{transcript}}",
            "in the middle": "Rubric.\n{{transcript}}\nAnswer in JSON.",
            "repeated": "Rubric.\n{{transcript}}\nAgain: {{transcript}}",
            "missing": "Rubric without a placeholder.\n\n  ",
        }
        for case, body in bodies.items():
            prefix, suffix = split_transcript_prompt(body, "TRANSCRIPT")
            self.assertEqual(prefix + suffix, old_inject_transcript(body, "TRANSCRIPT"), case)
            self.assertEqual(inject_transcript(body, "TRANSCRIPT"), old_inject_transcript(body, "TRANSCRIPT"), case)
            self.assertNotIn("TRANSCRIPT", prefix, case)

    def test_the_prefix_is_the_same_for_every_transcript(self) -> None:
        body = "Rubric.\n{{transcript}}\nAnswer."
        self.assertEqual(split_transcript_prompt(body, "one")[0], split_transcript_prompt(body, "two")[0])
        self.assertEqual(split_transcript_prompt(body, "one"), ("Rubric.\n", "one\nAnswer."))

    def test_a_missing_placeholder_keeps_the_separator_in_the_prefix(self) -> None:
        self.assertEqual(split_transcript_prompt("Rubric.  ", "tx"), ("Rubric.\n\n", "tx"))

    def test_the_kill_switch_marks_nothing_cacheable(self) -> None:
        self.assertEqual(cache_prefix_chars("Rubric.\n"), len("Rubric.\n"))
        with self.settings(JUDGE_PROMPT_CACHE=False):
            self.assertEqual(cache_prefix_chars("Rubric.\n"), 0)


class ExecutorCachePrefixTests(SimpleTestCase):
    def judge_call_kwargs(self) -> tuple[tuple, dict]:
        client = AsyncMock()
        client.generate_structured.return_value = (JudgeVerdict(passed=True, reasoning="ok"), LLMUsage())
        with patch("careerbench_runner.evals.executor.create_llm_client", return_value=client):
            async_to_sync(run_judge)("Rubric.\n\n{{transcript}}", "TX", "anthropic", "claude-x")
        return client.generate_structured.call_args.args, client.generate_structured.call_args.kwargs

    def test_the_judge_gets_the_unchanged_prompt_and_the_rubric_length(self) -> None:
        args, kwargs = self.judge_call_kwargs()
        self.assertEqual(args[0], "Rubric.\n\nTX")
        self.assertEqual(kwargs["cacheable_prefix_chars"], len("Rubric.\n\n"))

    @override_settings(JUDGE_PROMPT_CACHE=False)
    def test_with_caching_off_the_judge_gets_no_prefix(self) -> None:
        _args, kwargs = self.judge_call_kwargs()
        self.assertEqual(kwargs["cacheable_prefix_chars"], 0)


class CacheWriteCostTests(SimpleTestCase):
    def test_writes_are_priced_at_their_premium_and_batch_halves_the_total(self) -> None:
        # claude-opus-4-6 input is $5.00 per million tokens.
        usage = LLMUsage(input_tokens=1_000_000, cache_write_5m_tokens=1_000_000, cache_write_1h_tokens=1_000_000)
        sync_cost = cost_for_usage(usage, "claude-opus-4-6")
        self.assertAlmostEqual(sync_cost, 5.00 + 5.00 * 1.25 + 5.00 * 2.0)
        self.assertAlmostEqual(cost_for_usage(usage, "claude-opus-4-6", batch=True), sync_cost * 0.5)


class CacheWriteColumnTests(ExplorerFixtureMixin, TestCase):
    def record(self, usage: LLMUsage, stage: str) -> EvalResult:
        row = EvalResult.objects.filter(eval_run=self.run).first()
        EvalResult.objects.filter(pk=row.pk).update(**stage_usage_updates(usage, stage))
        row.refresh_from_db()
        return row

    def test_a_call_without_writes_leaves_the_column_empty(self) -> None:
        row = self.record(LLMUsage(input_tokens=100, cache_read_input_tokens=900), "judge")
        self.assertEqual(row.cache_write_tokens, {})

    def test_writes_add_up_per_stage_and_ttl(self) -> None:
        self.record(LLMUsage(input_tokens=10, cache_write_5m_tokens=300), "applicability")
        self.record(LLMUsage(input_tokens=10, cache_write_1h_tokens=2000), "judge")
        row = self.record(LLMUsage(input_tokens=10, cache_write_1h_tokens=500), "judge")
        self.assertEqual(
            row.cache_write_tokens,
            {"applicability": {"5m": 300, "1h": 0}, "judge": {"5m": 0, "1h": 2500}},
        )
        self.assertEqual(row.judge_prompt_tokens, 10 + 2000 + 10 + 500)
