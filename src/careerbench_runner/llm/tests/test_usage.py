"""LLMUsage builders from Anthropic / OpenAI / batch shapes."""
from __future__ import annotations

from types import SimpleNamespace

from django.test import SimpleTestCase

from careerbench_runner.llm.usage import (
    LLMUsage,
    add_cache_write_counts,
    stage_token_deltas,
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
        total = LLMUsage(1, 2, 3, 4, 5, 6) + LLMUsage(10, 20, 30, 40, 50, 60)
        self.assertEqual(total, LLMUsage(11, 22, 33, 44, 55, 66))

    def test_anthropic_cache_writes_are_split_by_ttl(self) -> None:
        usage = usage_from_anthropic(
            SimpleNamespace(
                input_tokens=10, output_tokens=40, cache_read_input_tokens=0, cache_creation_input_tokens=700,
                cache_creation=SimpleNamespace(ephemeral_5m_input_tokens=200, ephemeral_1h_input_tokens=500),
            )
        )
        self.assertEqual((usage.cache_write_5m_tokens, usage.cache_write_1h_tokens), (200, 500))

    def test_anthropic_cache_writes_without_a_breakdown_count_as_5m(self) -> None:
        usage = usage_from_anthropic(
            SimpleNamespace(input_tokens=10, output_tokens=40, cache_read_input_tokens=0, cache_creation_input_tokens=700)
        )
        self.assertEqual((usage.cache_write_5m_tokens, usage.cache_write_1h_tokens), (700, 0))

    def test_batch_dict_carries_cache_writes(self) -> None:
        usage = usage_from_batch_dict({"input_tokens": 5, "cache_write_5m_tokens": 7, "cache_write_1h_tokens": 9})
        self.assertEqual((usage.cache_write_5m_tokens, usage.cache_write_1h_tokens), (7, 9))

    def test_cache_writes_count_as_prompt_tokens(self) -> None:
        deltas = stage_token_deltas(LLMUsage(input_tokens=100, cache_read_input_tokens=50, cache_write_5m_tokens=20, cache_write_1h_tokens=30))
        self.assertEqual(deltas["prompt_tokens"], 150)
        self.assertEqual(deltas["cached_tokens"], 50)

    def test_openai_usage_maps_cache_writes_to_5m(self) -> None:
        usage = usage_from_openai(
            SimpleNamespace(
                prompt_tokens=100,
                completion_tokens=10,
                prompt_tokens_details=SimpleNamespace(cached_tokens=20, cache_write_tokens=30),
                completion_tokens_details=None,
            )
        )
        self.assertEqual(usage.input_tokens, 50)
        self.assertEqual(usage.cache_read_input_tokens, 20)
        self.assertEqual(usage.cache_write_5m_tokens, 30)

    def test_add_cache_write_counts_accumulates_by_stage_and_ttl(self) -> None:
        store = add_cache_write_counts({}, "persona", 10, 0)
        store = add_cache_write_counts(store, "persona", 5, 2)
        store = add_cache_write_counts(store, "advisor", 7, 0)
        self.assertEqual(store, {"persona": {"5m": 15, "1h": 2}, "advisor": {"5m": 7}})
