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
from careerbench_runner.evals.executor import GateUndecided, decide_gate, run_gate
from careerbench_runner.evals.judges import JUDGE_SOURCE_CONFIGURED, JUDGE_SOURCE_OVERRIDE, resolve_eval_gates
from careerbench_runner.evals.schemas import ApplicabilityVerdict, EvalRunSubmissionSchema, JudgeVerdict
from careerbench_runner.evals.services import EvalPairExecutor, EvalRunBuilder, EvalRunSubmissionService
from careerbench_runner.evals.tasks import start_eval_run
from careerbench_runner.evals.tests.test_batch_judging import FakeBatchClient
from careerbench_runner.evals.tests.test_tool_grounded import BOUND, TOOLS
from careerbench_runner.explorer.cost_estimate import call_cost, estimate_eval_run
from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, JudgeMode, TranscriptStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript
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


def says(applicable: bool) -> ApplicabilityVerdict:
    return ApplicabilityVerdict(applicable=applicable, reasoning="because")


class ReadApplicabilityTests(SimpleTestCase):
    def test_the_gates_judge_config_is_read_from_its_frontmatter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "applicability.md"
            path.write_text("---\njudge_config:\n  type: single\n  model: anthropic/claude-opus-5-5\n---\nApplies? {{transcript}}\n")
            body, tools, config = read_applicability(path)
        self.assertEqual((body, tools, config), ("Applies? {{transcript}}", None, {"type": "single", "model": "anthropic/claude-opus-5-5"}))

    def test_no_file_is_no_gate(self) -> None:
        self.assertEqual(read_applicability(Path("/nonexistent/applicability.md")), ("", None, None))


class ResolveEvalGatesTests(SimpleTestCase):
    def setUp(self) -> None:
        self.configured = SimpleNamespace(content_id=uuid.uuid4(), applicability_body="Applies?", applicability_judge_config=PANEL_GATE)
        self.unconfigured = SimpleNamespace(content_id=uuid.uuid4(), applicability_body="Applies?", applicability_judge_config=None)
        self.ungated = SimpleNamespace(content_id=uuid.uuid4(), applicability_body="", applicability_judge_config=SINGLE_GATE)

    def test_configured_runs_use_each_gates_own_judges_openai_included(self) -> None:
        resolved = resolve_eval_gates([self.configured, self.unconfigured, self.ungated], JUDGE_SOURCE_CONFIGURED)
        self.assertEqual(list(resolved), [str(self.configured.content_id)])
        self.assertEqual(resolved[str(self.configured.content_id)], SLOTS)

    def test_override_runs_gate_on_the_runs_applicability_model(self) -> None:
        self.assertEqual(resolve_eval_gates([self.configured], JUDGE_SOURCE_OVERRIDE), {})


class DecideGateTests(SimpleTestCase):
    def test_the_majority_decides(self) -> None:
        self.assertTrue(decide_gate(SLOTS, [says(True), says(True), says(False)]).applicable)
        self.assertFalse(decide_gate(SLOTS, [says(False), says(True), says(False)]).applicable)

    def test_the_reasoning_has_the_tally_and_every_vote(self) -> None:
        reasoning = decide_gate(SLOTS, [says(True), says(False), says(True)]).reasoning
        self.assertTrue(reasoning.startswith("2 of 3 judges say it applies."))
        self.assertIn("gpt-6.1-sol: does not apply. because", reasoning)

    def test_a_failed_vote_is_ignored_when_the_others_agree(self) -> None:
        verdict = decide_gate(SLOTS, [says(True), RuntimeError("HTTP 500"), says(True)])
        self.assertTrue(verdict.applicable)
        self.assertIn("gpt-6.1-sol: failed: HTTP 500", verdict.reasoning)

    def test_no_majority_left_is_an_error_that_keeps_the_tool_calls(self) -> None:
        voted = says(True)
        voted._tool_calls = [{"tool": "t"}]
        with self.assertRaises(GateUndecided) as ctx:
            decide_gate(SLOTS, [voted, RuntimeError("HTTP 500"), says(False)])
        self.assertEqual(ctx.exception.tool_calls, [{"tool": "t"}])

    def test_votes_of_one_model_are_numbered(self) -> None:
        votes = [{"provider": "anthropic", "model_identifier": "claude-opus-5-5", "vote_index": i} for i in range(3)]
        reasoning = decide_gate(votes, [says(True)] * 3).reasoning
        self.assertIn("claude-opus-5-5 (vote 3): applies.", reasoning)


class RunGateTests(SimpleTestCase):
    def test_every_member_is_called_with_its_own_model_and_effort(self) -> None:
        with patch("careerbench_runner.evals.executor.run_applicability", AsyncMock(return_value=says(True))) as call:
            async_to_sync(run_gate)("Applies? {{transcript}}", "chat", SLOTS)
        made = sorted((c.args[2], c.args[3], c.args[5]) for c in call.await_args_list)
        self.assertEqual(made, [("anthropic", "claude-opus-5-5", "high"), ("openai", "gpt-6-astra", "medium"), ("openai", "gpt-6.1-sol", "medium")])

    def test_a_single_gate_is_one_call_and_its_verdict(self) -> None:
        with patch("careerbench_runner.evals.executor.run_applicability", AsyncMock(return_value=says(False))) as call:
            verdict = async_to_sync(run_gate)("Applies? {{transcript}}", "chat", SLOTS[:1])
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

    def gated_eval(self, slug: str, gate: dict) -> EvalDefinition:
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
        run = self.submit(self.panel_eval)
        self.assertEqual(run.eval_gates, {str(self.panel_eval.content_id): SLOTS})

    def test_an_override_run_stores_none(self) -> None:
        run = self.submit(self.panel_eval, judges=[{"provider": "anthropic", "model_identifier": "claude-opus-4-6"}])
        self.assertEqual(run.eval_gates, {})

    @override_settings(JUDGE_TOOL_SERVERS=BOUND)
    def test_a_gate_that_calls_tools_cant_have_openai_members(self) -> None:
        EvalDefinition.objects.filter(pk=self.panel_eval.pk).update(applicability_tools=TOOLS)
        self.panel_eval.refresh_from_db()
        with self.assertRaises(ValueError) as ctx:
            self.submit(self.panel_eval)
        self.assertIn("every gate judge must be anthropic", str(ctx.exception))


class PairTests(GateRunFixture, TestCase):
    def test_the_panel_gates_the_pair_by_majority(self) -> None:
        run = self.submit(self.panel_eval)
        EvalRunBuilder().create_stubs(run, [str(self.tx.uuid)], [str(self.panel_eval.content_id)])
        stub = EvalResult.objects.select_related("transcript", "eval_definition", "eval_run").get(eval_run=run)
        by_model = {"claude-opus-5-5": says(False), "gpt-6.1-sol": says(False), "gpt-6-astra": says(True)}
        with patch(
            "careerbench_runner.evals.executor.run_applicability",
            AsyncMock(side_effect=lambda body, text, provider, model, tools, effort: by_model[model]),
        ), patch("careerbench_runner.evals.services.run_judge", AsyncMock(return_value=JudgeVerdict(passed=True, reasoning="ok"))) as judge:
            EvalPairExecutor().execute(stub)
        row = EvalResult.objects.get(eval_run=run)
        judge.assert_not_called()
        self.assertEqual((row.applicable, row.status), (False, EvalResultStatus.COMPLETED))
        self.assertTrue(row.applicability_reasoning.startswith("1 of 3 judges say it applies."))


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
        eval_definition = EvalDefinition(slug="g", judge_body="j", applicability_body="Applies?", applicability_judge_config=PANEL_GATE)
        estimate = estimate_eval_run(1, [eval_definition], JUDGE_SOURCE_CONFIGURED, [], batch=False)
        expected = sum(call_cost(m, 2000, 300) for m in ("claude-opus-5-5", "gpt-6.1-sol", "gpt-6-astra"))
        self.assertAlmostEqual(estimate.applicability_usd, expected)
