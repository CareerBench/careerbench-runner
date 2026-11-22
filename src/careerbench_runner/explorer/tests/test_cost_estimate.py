"""Back-of-envelope estimates: gating, judge slots, batch pricing, unpriced models and measured sizes."""
from django.test import SimpleTestCase, TestCase, override_settings

from careerbench_runner.content.models import EvalDefinition, Persona
from careerbench_runner.evals.judges import JUDGE_SOURCE_CONFIGURED, JUDGE_SOURCE_OVERRIDE
from careerbench_runner.evals.transcript import format_transcript
from careerbench_runner.explorer.cost_estimate import (
    APPLICABLE_RATE,
    CHARACTERS_PER_TOKEN,
    PERSONA_INPUT_TOKENS_PER_TURN,
    estimate_eval_run,
    estimate_persona,
    format_usd,
    judging_caveats,
    measure_transcript_tokens,
    persona_caching_caveat,
    rubric_tokens,
)
from careerbench_runner.jobs.enums import JobStatus, MessageRole, TranscriptStatus
from careerbench_runner.jobs.models import Message, SyntheticJob, Transcript
from careerbench_runner.targets.models import Target

OPUS_PANEL = [{"provider": "anthropic", "model_identifier": "claude-opus-4-6"}]
# Rubrics of 5000 (judge) and 3200 (applicability) tokens at 4 characters per token.
JUDGE_BODY = "x" * 20000
APPLICABILITY_BODY = "x" * 12800
TRANSCRIPT_TOKENS = 3840
# 8840 input tokens (transcript + judge rubric) at $5/M and 750 output tokens at $25/M.
OPUS_JUDGE_CALL = 0.06295
# 7040 input tokens (transcript + applicability rubric) at $3/M and 300 output tokens at $15/M.
SONNET_APPLICABILITY_CALL = 0.02562


def gated_eval() -> EvalDefinition:
    return EvalDefinition(slug="gated", judge_body=JUDGE_BODY, applicability_body=APPLICABILITY_BODY)


def ungated_eval() -> EvalDefinition:
    return EvalDefinition(slug="ungated", judge_body=JUDGE_BODY)


@override_settings(APPLICABILITY_LLM="claude-sonnet-4-6")
class EstimateEvalRunTests(SimpleTestCase):
    def test_ungated_eval_judges_every_pair_without_an_applicability_call(self):
        estimate = estimate_eval_run(
            100, [ungated_eval()], JUDGE_SOURCE_CONFIGURED, OPUS_PANEL, False, TRANSCRIPT_TOKENS
        )
        self.assertEqual(estimate.applicability_usd, 0)
        self.assertAlmostEqual(estimate.judges_usd, 100 * OPUS_JUDGE_CALL)
        self.assertFalse(estimate.has_applicability)

    def test_gated_eval_judges_only_the_applicable_share(self):
        estimate = estimate_eval_run(
            100, [gated_eval()], JUDGE_SOURCE_CONFIGURED, OPUS_PANEL, False, TRANSCRIPT_TOKENS
        )
        self.assertAlmostEqual(estimate.applicability_usd, 100 * SONNET_APPLICABILITY_CALL)
        self.assertAlmostEqual(estimate.judges_usd, 100 * APPLICABLE_RATE * OPUS_JUDGE_CALL)
        self.assertTrue(estimate.has_applicability)

    def test_every_judge_slot_is_priced_with_its_own_model(self):
        panel = OPUS_PANEL + [{"provider": "anthropic", "model_identifier": "claude-haiku-4-5"}]
        estimate = estimate_eval_run(100, [ungated_eval()], JUDGE_SOURCE_OVERRIDE, panel, False, TRANSCRIPT_TOKENS)
        haiku_call = 8840 * 1 / 1_000_000 + 750 * 5 / 1_000_000
        self.assertAlmostEqual(estimate.judges_usd, 100 * (OPUS_JUDGE_CALL + haiku_call))

    def test_configured_majority_vote_counts_each_vote(self):
        eval_definition = ungated_eval()
        eval_definition.judge_config = {"type": "majority_vote", "model": "anthropic/claude-opus-4-6", "votes": 3}
        estimate = estimate_eval_run(
            10, [eval_definition], JUDGE_SOURCE_CONFIGURED, OPUS_PANEL, False, TRANSCRIPT_TOKENS
        )
        self.assertAlmostEqual(estimate.judges_usd, 3 * 10 * OPUS_JUDGE_CALL)

    def test_batch_halves_applicability_and_judges(self):
        sync = estimate_eval_run(100, [gated_eval()], JUDGE_SOURCE_CONFIGURED, OPUS_PANEL, False, TRANSCRIPT_TOKENS)
        batch = estimate_eval_run(100, [gated_eval()], JUDGE_SOURCE_CONFIGURED, OPUS_PANEL, True, TRANSCRIPT_TOKENS)
        self.assertAlmostEqual(batch.applicability_usd, sync.applicability_usd / 2)
        self.assertAlmostEqual(batch.judges_usd, sync.judges_usd / 2)

    def test_unpriced_model_is_left_out_and_named(self):
        panel = OPUS_PANEL + [{"provider": "openrouter", "model_identifier": "some-vendor/some-model"}]
        estimate = estimate_eval_run(100, [ungated_eval()], JUDGE_SOURCE_OVERRIDE, panel, False, TRANSCRIPT_TOKENS)
        self.assertAlmostEqual(estimate.judges_usd, 100 * OPUS_JUDGE_CALL)
        self.assertEqual(estimate.unpriced_models, ["some-vendor/some-model"])


def stepped_eval() -> EvalDefinition:
    """Three llm steps with 1000-token prompts: a pinned Haiku step, one per judge slot, and a pinned
    Haiku step after it, which therefore also runs once per slot."""
    prompt = "x" * 4000 + "{{transcript}}"
    score_schema = {"type": "object", "properties": {"passed": {"type": "boolean"}, "rule": {"type": "string"}}}
    steps = {
        "facts": {"type": "llm", "model": "anthropic/claude-haiku-4-5", "prompt": prompt, "output_schema": {"type": "object"},
                  "tools": [{"server": "ref", "allow": ["lookup"]}]},
        "judge": {"type": "llm", "needs": ["facts"], "prompt": prompt, "output_schema": {"type": "object"}},
        "recheck": {"type": "llm", "model": "anthropic/claude-haiku-4-5", "needs": ["judge"], "prompt": prompt,
                    "output_schema": {"type": "object"}},
        "score": {"type": "python", "needs": ["recheck"], "output_schema": score_schema,
                  "function": {"file": "functions/score.py", "name": "score", "source": "def score(input):\n    return {}\n"}},
    }
    verdict = {"passed": "steps.score.output.passed", "reasoning": "steps.score.output.rule"}
    return EvalDefinition(slug="stepped", dag={"steps": steps, "verdict": verdict})


class EstimateDagEvalTests(SimpleTestCase):
    # 4840 input tokens (transcript + a 1000-token prompt) and 750 output tokens.
    HAIKU_CALL = 4840 * 1 / 1_000_000 + 750 * 5 / 1_000_000
    OPUS_CALL = 4840 * 5 / 1_000_000 + 750 * 25 / 1_000_000
    PANEL = OPUS_PANEL + [{"provider": "anthropic", "model_identifier": "claude-haiku-4-5"}]

    def test_a_shared_step_runs_once_and_a_slot_dependent_step_once_per_slot(self):
        estimate = estimate_eval_run(10, [stepped_eval()], JUDGE_SOURCE_OVERRIDE, self.PANEL, False, TRANSCRIPT_TOKENS)
        facts = self.HAIKU_CALL
        judge = self.OPUS_CALL + self.HAIKU_CALL
        recheck = 2 * self.HAIKU_CALL
        self.assertAlmostEqual(estimate.judges_usd, 10 * (facts + judge + recheck))
        self.assertEqual(estimate.applicability_usd, 0)
        self.assertFalse(estimate.has_applicability)

    def test_tool_steps_make_it_a_lower_bound(self):
        estimate = estimate_eval_run(10, [stepped_eval()], JUDGE_SOURCE_OVERRIDE, OPUS_PANEL, False, TRANSCRIPT_TOKENS)
        self.assertTrue(estimate.has_tool_steps)
        self.assertTrue(any("lower bound" in caveat for caveat in judging_caveats(estimate)))

    def test_steps_get_no_batch_discount(self):
        sync = estimate_eval_run(10, [stepped_eval()], JUDGE_SOURCE_OVERRIDE, OPUS_PANEL, False, TRANSCRIPT_TOKENS)
        batch = estimate_eval_run(10, [stepped_eval()], JUDGE_SOURCE_OVERRIDE, OPUS_PANEL, True, TRANSCRIPT_TOKENS)
        self.assertAlmostEqual(batch.judges_usd, sync.judges_usd)
        self.assertTrue(any("always run sync" in caveat for caveat in judging_caveats(batch)))


class RubricTokensTests(SimpleTestCase):
    def test_the_transcript_placeholder_is_not_counted(self):
        self.assertEqual(rubric_tokens("x" * 400 + "{{transcript}}"), 100)


class MeasureTranscriptTokensTests(TestCase):
    def setUp(self) -> None:
        target = Target.objects.create(name="t", interface="echo", url="https://x.test")
        self.job = SyntheticJob.objects.create(name="j", target=target, status=JobStatus.COMPLETED)
        self.persona = Persona.objects.create(user_persona="p", slug="p")

    def add_transcript(self, status: str, messages: list[tuple[str, str, bool]]) -> Transcript:
        transcript = Transcript.objects.create(parent_job=self.job, persona=self.persona, status=status)
        for sequence_number, (role, text, is_error) in enumerate(messages):
            Message.objects.create(
                transcript=transcript,
                type=role,
                text_content=text,
                sequence_number=sequence_number,
                is_error=is_error,
            )
        return transcript

    def test_matches_the_formatted_transcripts_judges_see(self):
        first = self.add_transcript(
            TranscriptStatus.COMPLETED,
            [
                (MessageRole.LEARNER, "How do I start networking? " * 10, False),
                (MessageRole.ADVISOR, "Start with people you already know. " * 40, False),
                (MessageRole.LEARNER, "This one errored", True),
                (MessageRole.ADVISOR, "", False),
            ],
        )
        second = self.add_transcript(
            TranscriptStatus.COMPLETED,
            [
                (MessageRole.LEARNER, "Should I apply? " * 5, False),
                (MessageRole.ADVISOR, "Here is how to decide. " * 80, False),
            ],
        )
        self.add_transcript(TranscriptStatus.FAILED, [(MessageRole.ADVISOR, "y" * 50000, False)])

        rendered_lengths = [len(format_transcript(first)), len(format_transcript(second))]
        average_characters = sum(rendered_lengths) / len(rendered_lengths)
        expected = average_characters / CHARACTERS_PER_TOKEN
        self.assertAlmostEqual(measure_transcript_tokens(self.job), expected, delta=2)

    def test_no_completed_conversations_measures_zero(self):
        self.add_transcript(TranscriptStatus.FAILED, [(MessageRole.ADVISOR, "hello", False)])
        self.assertEqual(measure_transcript_tokens(self.job), 0)


class EstimatePersonaTests(SimpleTestCase):
    def test_unpriced_persona_model(self):
        self.assertIsNone(estimate_persona(10, "anthropic/claude-sonnet-4.6", 40))

    @override_settings(GENERATION_PROMPT_CACHE=True)
    def test_persona_caching_caveat_names_the_full_price_assumption(self):
        note = persona_caching_caveat()
        self.assertIsNotNone(note)
        self.assertIn(f"{PERSONA_INPUT_TOKENS_PER_TURN:,}", note)

    @override_settings(GENERATION_PROMPT_CACHE=False)
    def test_persona_caching_caveat_is_off_when_caching_is_off(self):
        self.assertIsNone(persona_caching_caveat())


class FormatUsdTests(SimpleTestCase):
    def test_formats(self):
        self.assertEqual(format_usd(0), "$0.00")
        self.assertEqual(format_usd(0.004), "under $0.01")
        self.assertEqual(format_usd(0.0615), "$0.06")
        self.assertEqual(format_usd(2575.81), "$2,576")
