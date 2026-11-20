"""Applicability gates that bring their own judge_config: loading, resolving, voting, and running them."""
from __future__ import annotations

import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, TestCase, override_settings

from careerbench_runner.content.loader import read_applicability
from careerbench_runner.content.models import EvalDefinition, Persona
from careerbench_runner.evals.executor import decide_gate, run_gate
from careerbench_runner.evals.judges import JUDGE_SOURCE_CONFIGURED, JUDGE_SOURCE_OVERRIDE, resolve_eval_gates
from careerbench_runner.evals.schemas import ApplicabilityVerdict, EvalRunSubmissionSchema, JudgeVerdict
from careerbench_runner.evals.services import EvalPairExecutor, EvalRunBuilder, EvalRunSubmissionService
from careerbench_runner.evals.tasks import start_eval_run
from careerbench_runner.evals.tests.test_batch_judging import FakeBatchClient
from careerbench_runner.explorer.cost_estimate import call_cost, estimate_eval_run
from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, JudgeMode, TranscriptStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript
from careerbench_runner.llm.usage import LLMUsage
from careerbench_runner.targets.models import Target

PANEL_GATE = {
    "type": "panel",
    "judges": [
        {"model": "anthropic/claude-opus-5-5", "effort": "high"},
        {"model": "openai/gpt-6.1-sol", "effort": "medium"},
        {"model": "openai/gpt-6-astra", "effort": "medium"},
    ],
}
SINGLE_GATE = {"type": "single", "model": "anthropic/claude-opus-5-5", "effort": "high"}
SLOTS = [
    {"provider": "anthropic", "model_identifier": "claude-opus-5-5", "vote_index": 0, "effort": "high"},
    {"provider": "openai", "model_identifier": "gpt-6.1-sol", "vote_index": 0, "effort": "medium"},
    {"provider": "openai", "model_identifier": "gpt-6-astra", "vote_index": 0, "effort": "medium"},
]


def says(applicable: bool) -> tuple[ApplicabilityVerdict, LLMUsage]:
    return ApplicabilityVerdict(applicable=applicable, reasoning="because"), LLMUsage()


def ok_judge() -> tuple[JudgeVerdict, LLMUsage]:
    return JudgeVerdict(passed=True, reasoning="ok"), LLMUsage()


class ReadApplicabilityTests(SimpleTestCase):
    def test_the_gates_judge_config_is_read_from_its_frontmatter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "applicability.md"
            path.write_text("---\njudge_config:\n  type: single\n  model: anthropic/claude-opus-5-5\n---\nApplies? {{transcript}}\n")
            body, meta = read_applicability(path)
        self.assertEqual((body, meta.get("judge_config")), ("Applies? {{transcript}}", {"type": "single", "model": "anthropic/claude-opus-5-5"}))

    def test_no_frontmatter_is_no_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "applicability.md"
            path.write_text("Applies? {{transcript}}\n")
            self.assertEqual(read_applicability(path), ("Applies? {{transcript}}", {}))

    def test_no_file_is_no_gate(self) -> None:
        self.assertEqual(read_applicability(Path("/nonexistent/applicability.md")), ("", {}))


class ResolveEvalGatesTests(SimpleTestCase):
    def setUp(self) -> None:
        self.configured = SimpleNamespace(content_id=uuid.uuid4(), applicability_body="Applies?", applicability_judge_config=PANEL_GATE)
        self.unconfigured = SimpleNamespace(content_id=uuid.uuid4(), applicability_body="Applies?", applicability_judge_config=None)
        self.ungated = SimpleNamespace(content_id=uuid.uuid4(), applicability_body="", applicability_judge_config=SINGLE_GATE)

    def test_configured_runs_use_each_gates_own_judges(self) -> None:
        resolved = resolve_eval_gates([self.configured, self.unconfigured, self.ungated], JUDGE_SOURCE_CONFIGURED)
        self.assertEqual(resolved, {str(self.configured.content_id): SLOTS})

    def test_override_runs_gate_on_the_runs_applicability_model(self) -> None:
        self.assertEqual(resolve_eval_gates([self.configured], JUDGE_SOURCE_OVERRIDE), {})


class DecideGateTests(SimpleTestCase):
    def test_the_majority_decides(self) -> None:
        self.assertTrue(decide_gate(SLOTS, [says(True), says(True), says(False)])[0].applicable)
        self.assertFalse(decide_gate(SLOTS, [says(False), says(True), says(False)])[0].applicable)

    def test_the_reasoning_has_the_tally_and_every_vote(self) -> None:
        reasoning = decide_gate(SLOTS, [says(True), says(False), says(True)])[0].reasoning
        self.assertTrue(reasoning.startswith("2 of 3 judges say it applies."))
        self.assertIn("gpt-6.1-sol: does not apply. because", reasoning)

    def test_a_failed_vote_is_ignored_when_the_others_agree(self) -> None:
        verdict, _usage, _cost = decide_gate(SLOTS, [says(True), RuntimeError("HTTP 500"), says(True)])
        self.assertTrue(verdict.applicable)
        self.assertIn("gpt-6.1-sol: failed: HTTP 500", verdict.reasoning)

    def test_no_majority_left_is_an_error(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            decide_gate(SLOTS, [says(True), RuntimeError("HTTP 500"), says(False)])
        self.assertIn("no majority", str(ctx.exception))

    def test_each_vote_is_priced_on_its_own_model(self) -> None:
        million_in = LLMUsage(input_tokens=1_000_000)
        votes = [(ApplicabilityVerdict(applicable=True, reasoning="yes"), million_in)] * 3
        _verdict, usage, cost = decide_gate(SLOTS, [votes[0], RuntimeError("HTTP 500"), votes[2]])
        self.assertEqual(usage.input_tokens, 2_000_000)
        # Opus 5.5 at $4.00 and GPT-6 Astra at $10.00 per million; the failed GPT-6.1 Sol vote costs nothing.
        self.assertAlmostEqual(cost, 4.00 + 10.00)

    def test_votes_of_one_model_are_numbered(self) -> None:
        votes = [{"provider": "anthropic", "model_identifier": "claude-opus-5-5", "vote_index": i} for i in range(3)]
        reasoning = decide_gate(votes, [says(True)] * 3)[0].reasoning
        self.assertIn("claude-opus-5-5 (vote 3): applies.", reasoning)


class RunGateTests(SimpleTestCase):
    def test_every_member_is_called_with_its_own_model_and_effort(self) -> None:
        with patch("careerbench_runner.evals.executor.run_applicability", AsyncMock(return_value=says(True))) as call:
            async_to_sync(run_gate)("Applies? {{transcript}}", "chat", SLOTS)
        made = sorted(c.args[2:] for c in call.await_args_list)
        self.assertEqual(made, [("anthropic", "claude-opus-5-5", "high"), ("openai", "gpt-6-astra", "medium"), ("openai", "gpt-6.1-sol", "medium")])

    def test_a_single_gate_is_one_call_and_its_verdict(self) -> None:
        with patch("careerbench_runner.evals.executor.run_applicability", AsyncMock(return_value=says(False))) as call:
            verdict, _usage, _cost = async_to_sync(run_gate)("Applies? {{transcript}}", "chat", SLOTS[:1])
        self.assertEqual((call.await_count, verdict.reasoning), (1, "because"))


class GateRunFixture:
    def setUp(self) -> None:
        super().setUp()
        target = Target.objects.create(name="t", interface="echo", url="https://x.test")
        self.job = SyntheticJob.objects.create(name="j", target=target, status=JobStatus.COMPLETED)
        persona = Persona.objects.create(user_persona="p", slug="p")
        self.tx = Transcript.objects.create(parent_job=self.job, persona=persona, status=TranscriptStatus.COMPLETED)
        self.panel_eval = self.gated_eval("panel", PANEL_GATE)
        self.single_eval = self.gated_eval("single", SINGLE_GATE)
        self.plain_eval = self.gated_eval("plain", None)

    def gated_eval(self, slug: str, gate: dict | None) -> EvalDefinition:
        return EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug=slug, name=slug, content_hash="h", judge_body="Judge {{transcript}}",
            applicability_body="Applies? {{transcript}}", applicability_judge_config=gate,
            judge_config={"type": "single", "model": "anthropic/claude-opus-4-6"},
        )

    def submit(self, *evals: EvalDefinition, **fields) -> EvalRun:
        payload = EvalRunSubmissionSchema(
            eval_run_name="r", synthetic_job_id=self.job.uuid, eval_ids=[e.content_id for e in evals], **fields
        )
        with patch("careerbench_runner.evals.tasks.start_eval_run.delay"):
            accepted = EvalRunSubmissionService().submit(payload, skip_gate=True)
        return EvalRun.objects.get(uuid=accepted.eval_run_id)


class SubmissionTests(GateRunFixture, TestCase):
    def test_a_configured_run_stores_each_gates_judges(self) -> None:
        run = self.submit(self.panel_eval, self.plain_eval)
        self.assertEqual(run.gate_slots, {str(self.panel_eval.content_id): SLOTS})

    def test_an_override_run_stores_none(self) -> None:
        run = self.submit(self.panel_eval, judges=[{"provider": "anthropic", "model_identifier": "claude-opus-4-6"}])
        self.assertEqual(run.gate_slots, {})


class PairTests(GateRunFixture, TestCase):
    def execute(self, run: EvalRun, eval_definition: EvalDefinition, gate_call: AsyncMock) -> EvalResult:
        EvalRunBuilder().create_stubs(run, [str(self.tx.uuid)], [str(eval_definition.content_id)])
        stub = EvalResult.objects.select_related("transcript", "eval_definition", "eval_run").get(eval_run=run)
        with patch("careerbench_runner.evals.executor.run_applicability", gate_call), \
                patch("careerbench_runner.evals.services.run_judge", AsyncMock(return_value=ok_judge())):
            EvalPairExecutor().execute(stub)
        return EvalResult.objects.filter(eval_run=run).first()

    def test_the_panel_gates_the_pair_by_majority(self) -> None:
        run = self.submit(self.panel_eval)
        by_model = {"claude-opus-5-5": says(False), "gpt-6.1-sol": says(False), "gpt-6-astra": says(True)}
        row = self.execute(run, self.panel_eval, AsyncMock(side_effect=lambda body, text, provider, model, effort: by_model[model]))
        self.assertEqual((row.applicable, row.status), (False, EvalResultStatus.COMPLETED))
        self.assertTrue(row.applicability_reasoning.startswith("1 of 3 judges say it applies."))

    @override_settings(APPLICABILITY_LLM="claude-haiku-4-5")
    def test_a_gate_without_its_own_config_asks_the_runs_applicability_model(self) -> None:
        run = self.submit(self.plain_eval)
        gate_call = AsyncMock(return_value=says(False))
        self.execute(run, self.plain_eval, gate_call)
        gate_call.assert_awaited_once()
        self.assertEqual(gate_call.await_args.args[2:], ("anthropic", "claude-haiku-4-5", None))

    def test_sync_path_stores_gate_and_judge_tokens_separately(self) -> None:
        run = self.submit(self.single_eval)
        gate_usage = LLMUsage(input_tokens=100, output_tokens=30, cache_read_input_tokens=40, reasoning_tokens=0)
        judge_usage = LLMUsage(input_tokens=200, output_tokens=80, cache_read_input_tokens=60, reasoning_tokens=12)
        gate_call = AsyncMock(
            return_value=(ApplicabilityVerdict(applicable=True, reasoning="yes"), gate_usage)
        )
        judge_call = AsyncMock(
            return_value=(JudgeVerdict(passed=True, reasoning="ok"), judge_usage)
        )
        EvalRunBuilder().create_stubs(run, [str(self.tx.uuid)], [str(self.single_eval.content_id)])
        stub = EvalResult.objects.select_related("transcript", "eval_definition", "eval_run").get(eval_run=run)
        with patch("careerbench_runner.evals.executor.run_applicability", gate_call), \
                patch("careerbench_runner.evals.services.run_judge", judge_call):
            EvalPairExecutor().execute(stub)
        row = EvalResult.objects.get(eval_run=run)
        self.assertEqual(
            (row.applicability_prompt_tokens, row.applicability_completion_tokens, row.applicability_reasoning_tokens),
            (100, 30, 0),
        )
        self.assertEqual(
            (row.judge_prompt_tokens, row.judge_completion_tokens, row.judge_reasoning_tokens),
            (200, 80, 12),
        )
        self.assertEqual((row.applicability_cached_tokens, row.judge_cached_tokens), (40, 60))
        self.assertGreater(row.total_cost, 0)


class BatchModeTests(GateRunFixture, TestCase):
    def test_a_single_gate_is_batched_on_its_own_model_and_a_panel_is_gated_inline(self) -> None:
        fake = FakeBatchClient()
        run = self.submit(self.panel_eval, self.single_eval, judge_mode=JudgeMode.BATCH)
        with patch("careerbench_runner.evals.batching.batch_client_for", side_effect=lambda p: fake if p == "anthropic" else None), \
                patch("careerbench_runner.evals.executor.run_applicability", AsyncMock(return_value=says(True))) as gate_call:
            start_eval_run(str(run.uuid), [str(self.tx.uuid)], [str(self.panel_eval.content_id), str(self.single_eval.content_id)])
        (request,) = fake.submitted[fake.latest()]
        self.assertEqual((request.model, request.effort), ("claude-opus-5-5", "high"))
        self.assertEqual(sorted(c.args[3] for c in gate_call.await_args_list), ["claude-opus-5-5", "gpt-6-astra", "gpt-6.1-sol"])
        panel_row = EvalResult.objects.get(eval_run=run, eval_definition=self.panel_eval)
        self.assertTrue(panel_row.applicability_reasoning.startswith("3 of 3 judges say it applies."))


class EstimateTests(SimpleTestCase):
    def test_a_panel_gate_prices_each_member(self) -> None:
        eval_definition = EvalDefinition(
            slug="g", judge_body="j", applicability_body="x" * 12800, applicability_judge_config=PANEL_GATE
        )
        estimate = estimate_eval_run(
            1, [eval_definition], JUDGE_SOURCE_CONFIGURED, [], batch=False, transcript_tokens=3840
        )
        # The 3840-token transcript plus the 12,800-character (3200-token) applicability rubric.
        expected = sum(call_cost(m, 7040, 300) or 0 for m in ("claude-opus-5-5", "gpt-6.1-sol", "gpt-6-astra"))
        self.assertAlmostEqual(estimate.applicability_usd, expected)
