"""Cost calculation: priced models, cache hits, dated identifiers, unknown models."""
from django.test import SimpleTestCase

from careerbench_runner.llm.cost import CostCalculator


class CostCalculatorTests(SimpleTestCase):
    def setUp(self):
        self.calc = CostCalculator()

    def test_anthropic_call_is_priced_from_the_table(self):
        cost = self.calc.cost_for(prompt_tokens=1_000_000, completion_tokens=100_000, model_identifier="claude-opus-4-6")
        self.assertAlmostEqual(cost, 5.00 + 2.50)

    def test_cache_hits_use_the_cached_rate(self):
        cost = self.calc.cost_for(prompt_tokens=0, completion_tokens=0, cached_tokens=1_000_000, model_identifier="claude-sonnet-4-6")
        self.assertAlmostEqual(cost, 0.30)

    def test_cache_writes_carry_their_ttl_premium(self):
        five_minute = self.calc.cost_for(0, 0, model_identifier="claude-opus-4-6", cache_write_5m_tokens=1_000_000)
        one_hour = self.calc.cost_for(0, 0, model_identifier="claude-opus-4-6", cache_write_1h_tokens=1_000_000)
        self.assertAlmostEqual(five_minute, 5.00 * 1.25)
        self.assertAlmostEqual(one_hour, 5.00 * 2.0)

    def test_dated_identifier_prices_as_its_family(self):
        dated = self.calc.cost_for(1_000_000, 0, model_identifier="claude-haiku-4-5-20251001")
        self.assertGreater(dated, 0)
        self.assertEqual(dated, self.calc.cost_for(1_000_000, 0, model_identifier="claude-haiku-4-5"))

    def test_longest_family_wins(self):
        # "claude-opus-4-6-20260301" must not fall back to a shorter key such as a future "claude-opus-4".
        self.assertEqual(
            self.calc.cost_for(1_000_000, 0, model_identifier="claude-opus-4-6-20260301"),
            self.calc.cost_for(1_000_000, 0, model_identifier="claude-opus-4-6"),
        )

    def test_unknown_model_costs_nothing(self):
        self.assertEqual(self.calc.cost_for(1_000, 10, model_identifier="some-unknown-model"), 0.0)
