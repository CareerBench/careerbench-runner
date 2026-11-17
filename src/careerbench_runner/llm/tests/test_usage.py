"""LLMUsage builders from Anthropic / OpenAI / batch shapes."""
from __future__ import annotations

from types import SimpleNamespace

from django.test import SimpleTestCase

from careerbench_runner.llm.usage import (
    LLMUsage,
    usage_from_anthropic,
    usage_from_batch_dict,
    usage_from_openai,
)


class UsageBuilderTests(SimpleTestCase):
    def test_anthropic_usage_has_no_reasoning_breakdown(self) -> None:
        usage = usage_from_anthropic(
            SimpleNamespace(input_tokens=10, output_tokens=40, cache_read_input_tokens=3)
        )
        self.assertEqual(usage, LLMUsage(10, 40, 3, 0))

    def test_openai_usage_subtracts_cache_and_reads_reasoning(self) -> None:
        usage = usage_from_openai(
            SimpleNamespace(
                prompt_tokens=100,
                completion_tokens=50,
                prompt_tokens_details=SimpleNamespace(cached_tokens=20),
                completion_tokens_details=SimpleNamespace(reasoning_tokens=12),
            )
        )
        self.assertEqual(usage, LLMUsage(80, 50, 20, 12))

    def test_batch_dict_carries_reasoning(self) -> None:
        usage = usage_from_batch_dict(
            {"input_tokens": 5, "output_tokens": 9, "cache_read_input_tokens": 1, "reasoning_tokens": 4}
        )
        self.assertEqual(usage, LLMUsage(5, 9, 1, 4))

    def test_usage_adds(self) -> None:
        total = LLMUsage(1, 2, 3, 4) + LLMUsage(10, 20, 30, 40)
        self.assertEqual(total, LLMUsage(11, 22, 33, 44))
