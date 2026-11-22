"""Back-of-envelope estimates: the spreadsheet scenario, gating, judge slots, batch pricing and unpriced models."""
from django.test import SimpleTestCase, override_settings

from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.evals.judges import JUDGE_SOURCE_CONFIGURED, JUDGE_SOURCE_OVERRIDE
from careerbench_runner.explorer.cost_estimate import (
    estimate_eval_run,
    estimate_persona,
    eval_run_estimate_text,
    format_usd,
)

OPUS_PANEL = [{"provider": "anthropic", "model_identifier": "claude-opus-4-6"}]


def gated_eval() -> EvalDefinition:
    return EvalDefinition(slug="gated", judge_body="j", applicability_body="Does it apply?")


def ungated_eval() -> EvalDefinition:
    return EvalDefinition(slug="ungated", judge_body="j")


@override_settings(APPLICABILITY_LLM="claude-sonnet-4-6")
class EstimateEvalRunTests(SimpleTestCase):
    def test_spreadsheet_scenario(self):
        estimate = estimate_eval_run(2184, [gated_eval()] * 52, JUDGE_SOURCE_CONFIGURED, OPUS_PANEL, batch=False)
        self.assertAlmostEqual(estimate.applicability_usd, 1192.46, places=2)
        self.assertAlmostEqual(estimate.judges_usd, 1280.48, places=2)
        self.assertEqual(estimate.unpriced_models, [])

    def test_ungated_eval_judges_every_pair_without_an_applicability_call(self):
        estimate = estimate_eval_run(100, [ungated_eval()], JUDGE_SOURCE_CONFIGURED, OPUS_PANEL, batch=False)
        self.assertEqual(estimate.applicability_usd, 0)
        self.assertAlmostEqual(estimate.judges_usd, 100 * 0.0205)
        self.assertFalse(estimate.has_applicability)

    def test_every_judge_slot_is_priced_with_its_own_model(self):
        panel = OPUS_PANEL + [{"provider": "anthropic", "model_identifier": "claude-haiku-4-5"}]
        estimate = estimate_eval_run(100, [ungated_eval()], JUDGE_SOURCE_OVERRIDE, panel, batch=False)
        haiku_call = 2100 * 1 / 1_000_000 + 400 * 5 / 1_000_000
        self.assertAlmostEqual(estimate.judges_usd, 100 * (0.0205 + haiku_call))

    def test_configured_majority_vote_counts_each_vote(self):
        eval_definition = ungated_eval()
        eval_definition.judge_config = {"type": "majority_vote", "model": "anthropic/claude-opus-4-6", "votes": 3}
        estimate = estimate_eval_run(10, [eval_definition], JUDGE_SOURCE_CONFIGURED, OPUS_PANEL, batch=False)
        self.assertAlmostEqual(estimate.judges_usd, 3 * 10 * 0.0205)

    def test_batch_halves_applicability_and_judges(self):
        sync = estimate_eval_run(100, [gated_eval()], JUDGE_SOURCE_CONFIGURED, OPUS_PANEL, batch=False)
        batch = estimate_eval_run(100, [gated_eval()], JUDGE_SOURCE_CONFIGURED, OPUS_PANEL, batch=True)
        self.assertAlmostEqual(batch.applicability_usd, sync.applicability_usd / 2)
        self.assertAlmostEqual(batch.judges_usd, sync.judges_usd / 2)

    def test_unpriced_model_is_left_out_and_named(self):
        panel = OPUS_PANEL + [{"provider": "openrouter", "model_identifier": "some-vendor/some-model"}]
        estimate = estimate_eval_run(100, [ungated_eval()], JUDGE_SOURCE_OVERRIDE, panel, batch=False)
        self.assertAlmostEqual(estimate.judges_usd, 100 * 0.0205)
        self.assertEqual(estimate.unpriced_models, ["some-vendor/some-model"])
        self.assertIn("some-vendor/some-model has no price on file, so those calls aren't counted.", eval_run_estimate_text(estimate))

    def test_nothing_priced_says_it_cannot_estimate(self):
        panel = [{"provider": "openrouter", "model_identifier": "some-vendor/some-model"}]
        estimate = estimate_eval_run(100, [ungated_eval()], JUDGE_SOURCE_OVERRIDE, panel, batch=False)
        self.assertEqual(eval_run_estimate_text(estimate), "Can't estimate: some-vendor/some-model has no price on file.")

    def test_text_shows_the_total_and_breakdown(self):
        estimate = estimate_eval_run(2184, [gated_eval()] * 52, JUDGE_SOURCE_CONFIGURED, OPUS_PANEL, batch=False)
        text = eval_run_estimate_text(estimate)
        self.assertTrue(text.startswith("About $2,473 ($1,192 for applicability checks, $1,280 for judging)."))
        self.assertIn("apply to 55% of conversations", text)
        self.assertNotIn("batch discount", text)

    def test_batch_text_mentions_the_discount(self):
        estimate = estimate_eval_run(10, [ungated_eval()], JUDGE_SOURCE_CONFIGURED, OPUS_PANEL, batch=True)
        self.assertIn("It includes the batch discount.", eval_run_estimate_text(estimate))

    def test_thinking_judges_are_flagged(self):
        panel = [{"provider": "anthropic", "model_identifier": "claude-opus-4-6", "effort": "high"}]
        estimate = estimate_eval_run(10, [ungated_eval()], JUDGE_SOURCE_OVERRIDE, panel, batch=False)
        self.assertIn("Judges that use thinking will cost more.", eval_run_estimate_text(estimate))


def stepped_eval() -> EvalDefinition:
    """A pinned haiku step that calls a tool, then a step on each judge slot, then a python step."""
    dag = {
        "steps": {
            "gate": {"type": "llm", "model": "anthropic/claude-haiku-4-5", "prompt": "Applies? {{transcript}}",
                     "tools": [{"server": "ref", "allow": ["lookup"]}], "output_schema": {"type": "object"}},
            "grade": {"type": "llm", "needs": ["gate"], "prompt": "Grade. {{transcript}}", "output_schema": {"type": "object"}},
            "score": {"type": "python", "needs": ["grade"], "input": {"grade": "steps.grade.output"},
                      "function": {"file": "f.py", "name": "score", "source": "def score(input):\n    return {}\n"},
                      "output_schema": {"type": "object"}},
        },
        "verdict": {"passed": "steps.score.output.passed", "reasoning": "steps.score.output.rule"},
    }
    return EvalDefinition(slug="stepped", judge_body="", applicability_body="", dag=dag)


@override_settings(APPLICABILITY_LLM="claude-sonnet-4-6")
class EstimateDagEvalTests(SimpleTestCase):
    HAIKU_CALL = 2100 * 1 / 1_000_000 + 400 * 5 / 1_000_000
    OPUS_CALL = 0.0205

    def test_a_pinned_step_is_priced_once_and_a_slot_step_once_per_slot(self):
        panel = OPUS_PANEL + [{"provider": "anthropic", "model_identifier": "claude-haiku-4-5"}]
        estimate = estimate_eval_run(10, [stepped_eval()], JUDGE_SOURCE_OVERRIDE, panel, batch=False)
        per_conversation = self.HAIKU_CALL + self.OPUS_CALL + self.HAIKU_CALL
        self.assertAlmostEqual(estimate.judges_usd, 10 * per_conversation)
        self.assertEqual(estimate.applicability_usd, 0)
        self.assertFalse(estimate.has_applicability)

    def test_tool_steps_make_it_a_lower_bound(self):
        estimate = estimate_eval_run(10, [stepped_eval()], JUDGE_SOURCE_OVERRIDE, OPUS_PANEL, batch=False)
        self.assertTrue(estimate.has_tool_steps)
        self.assertIn("treat it as a lower bound", eval_run_estimate_text(estimate))

    def test_steps_get_no_batch_discount(self):
        sync = estimate_eval_run(10, [stepped_eval()], JUDGE_SOURCE_OVERRIDE, OPUS_PANEL, batch=False)
        batch = estimate_eval_run(10, [stepped_eval()], JUDGE_SOURCE_OVERRIDE, OPUS_PANEL, batch=True)
        self.assertAlmostEqual(batch.judges_usd, sync.judges_usd)
        self.assertIn("always run sync", eval_run_estimate_text(batch))


class EstimatePersonaTests(SimpleTestCase):
    def test_spreadsheet_generation_cost(self):
        self.assertAlmostEqual(estimate_persona(2184, "claude-sonnet-4-6"), 102.87, places=2)

    def test_unpriced_persona_model(self):
        self.assertIsNone(estimate_persona(10, "anthropic/claude-sonnet-4.6"))


class FormatUsdTests(SimpleTestCase):
    def test_formats(self):
        self.assertEqual(format_usd(0), "$0.00")
        self.assertEqual(format_usd(0.004), "under $0.01")
        self.assertEqual(format_usd(0.0615), "$0.06")
        self.assertEqual(format_usd(2575.81), "$2,576")
