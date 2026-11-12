"""Evals whose prompts call MCP tools: the connector request, the tool loop, guards and recording."""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, TestCase, override_settings

from careerbench_runner.content.models import EvalDefinition, Persona
from careerbench_runner.evals.executor import run_judge
from careerbench_runner.evals.schemas import ApplicabilityVerdict, EvalRunSubmissionSchema, JudgeVerdict
from careerbench_runner.evals.services import EvalPairExecutor, EvalRunBuilder, EvalRunSubmissionService
from careerbench_runner.evals.tasks import start_eval_run
from careerbench_runner.jobs.enums import EvalResultStatus, JobStatus, JudgeMode, TranscriptStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript
from careerbench_runner.llm.anthropic_client import MCP_CONNECTOR_BETA, AnthropicClient
from careerbench_runner.llm.errors import ToolLoopError
from careerbench_runner.targets.models import Target

TOOLS = [{"server": "occupation_reference", "allow": ["find_occupation", "related_occupations"]}]
BOUND = {"occupation_reference": {"url": "https://mcp.example.org/", "authorization_token": "secret"}}
CALL = {"server": "occupation_reference", "tool": "find_occupation", "input": {"query": "biologist"}, "result": "OC-05", "is_error": False}


def tool_use(block_id: str, name: str, query: str) -> SimpleNamespace:
    return SimpleNamespace(type="mcp_tool_use", id=block_id, name=name, server_name="occupation_reference", input={"query": query})


def tool_result(block_id: str, text: str, is_error: bool = False) -> SimpleNamespace:
    return SimpleNamespace(type="mcp_tool_result", tool_use_id=block_id, content=[SimpleNamespace(text=text)], is_error=is_error)


def text(parsed) -> SimpleNamespace:
    return SimpleNamespace(type="text", text="{}", parsed_output=parsed)


def reply(content: list, stop_reason: str, parsed=None) -> SimpleNamespace:
    """A reply whose last block is a parsed text block when ``parsed`` is given."""
    if parsed is not None:
        content = [*content, text(parsed)]
    return SimpleNamespace(content=content, stop_reason=stop_reason)


@override_settings(JUDGE_TOOL_MAX_CONTINUATIONS=2, ANTHROPIC_API_KEY="k", PERSONA_MAX_RETRIES=1)
class ConnectorCallTests(SimpleTestCase):
    def client_replying(self, *replies) -> tuple[AnthropicClient, AsyncMock]:
        client = AnthropicClient(thinking_type="adaptive", thinking_effort="medium", rate_limits=MagicMock(wait=AsyncMock()))
        parse = AsyncMock(side_effect=list(replies))
        sdk = MagicMock()
        sdk.with_options.return_value.beta.messages.parse = parse
        client._client = sdk
        return client, parse

    def servers(self) -> list[dict]:
        return [{"name": "occupation_reference", "url": "https://mcp.example.org/", "authorization_token": "secret", "allow": ["find_occupation"]}]

    def test_the_request_names_the_server_and_allows_only_its_listed_tools(self) -> None:
        verdict = JudgeVerdict(passed=True, reasoning="In the list.")
        client, parse = self.client_replying(reply([], "end_turn", verdict))
        result, calls = async_to_sync(client.generate_structured_with_tools)("p", "claude-x", JudgeVerdict, self.servers())
        self.assertEqual((result, calls), (verdict, []))
        kwargs = parse.await_args.kwargs
        self.assertEqual(kwargs["betas"], [MCP_CONNECTOR_BETA])
        self.assertEqual(
            kwargs["mcp_servers"],
            [{"type": "url", "name": "occupation_reference", "url": "https://mcp.example.org/", "authorization_token": "secret"}],
        )
        self.assertEqual(
            kwargs["tools"],
            [{"type": "mcp_toolset", "mcp_server_name": "occupation_reference", "default_config": {"enabled": False}, "configs": {"find_occupation": {"enabled": True}}}],
        )
        self.assertEqual(kwargs["output_format"], JudgeVerdict)
        self.assertEqual(kwargs["output_config"], {"effort": "medium"})

    def test_a_paused_tool_loop_is_resumed_and_every_call_is_logged(self) -> None:
        first = [tool_use("t1", "find_occupation", "biologist"), tool_result("t1", "OC-05")]
        second = [tool_use("t2", "related_occupations", "OC-05"), tool_result("t2", "x" * 5000)]
        verdict = JudgeVerdict(passed=False, reasoning="Not in the list.")
        client, parse = self.client_replying(reply(first, "pause_turn"), reply(second, "end_turn", verdict))
        result, calls = async_to_sync(client.generate_structured_with_tools)("p", "claude-x", JudgeVerdict, self.servers())
        self.assertEqual(result, verdict)
        resumed = parse.await_args_list[1].kwargs["messages"]  # the first reply carries no answer yet
        self.assertEqual(resumed, [{"role": "user", "content": "p"}, {"role": "assistant", "content": first}])
        self.assertEqual([c["tool"] for c in calls], ["find_occupation", "related_occupations"])
        self.assertEqual(calls[0], {"server": "occupation_reference", "tool": "find_occupation", "input": {"query": "biologist"}, "result": "OC-05", "is_error": False})
        self.assertEqual(len(calls[1]["result"]), 4000)

    def test_a_loop_that_never_answers_fails_with_its_calls(self) -> None:
        paused = reply([tool_use("t1", "find_occupation", "biologist"), tool_result("t1", "OC-05")], "pause_turn")
        client, parse = self.client_replying(paused, paused, paused)
        with self.assertRaises(ToolLoopError) as ctx:
            async_to_sync(client.generate_structured_with_tools)("p", "claude-x", JudgeVerdict, self.servers())
        self.assertEqual(parse.await_count, 3)
        self.assertEqual(len(ctx.exception.tool_calls), 3)

    def test_the_answer_after_the_tool_calls_wins_over_a_text_block_before_them(self) -> None:
        early = JudgeVerdict(passed=False, reasoning="Placeholder, running tools now.")
        final = JudgeVerdict(passed=True, reasoning="On the related list.")
        blocks = [text(early), tool_use("t1", "find_occupation", "receptionist"), tool_result("t1", "OC-17")]
        client, _parse = self.client_replying(reply(blocks, "end_turn", final))
        result, calls = async_to_sync(client.generate_structured_with_tools)("p", "claude-x", JudgeVerdict, self.servers())
        self.assertEqual(result, final)
        self.assertEqual(len(calls), 1)

    def test_a_reply_without_structured_output_fails_with_its_calls(self) -> None:
        client, _parse = self.client_replying(reply([tool_use("t1", "find_occupation", "x"), tool_result("t1", "boom", True)], "refusal"))
        with self.assertRaises(ToolLoopError) as ctx:
            async_to_sync(client.generate_structured_with_tools)("p", "claude-x", JudgeVerdict, self.servers())
        self.assertIn("refusal", str(ctx.exception))
        self.assertTrue(ctx.exception.tool_calls[0]["is_error"])

    def test_the_verdict_schema_has_no_tool_calls(self) -> None:
        self.assertNotIn("tool_calls", JudgeVerdict.model_json_schema()["properties"])
        self.assertNotIn("tool_calls", ApplicabilityVerdict.model_json_schema()["properties"])


class FakeToolClient:
    def __init__(self, verdict) -> None:
        self.generate_structured_with_tools = AsyncMock(return_value=(verdict, [CALL]))
        self.aclose = AsyncMock()


@override_settings(JUDGE_TOOL_SERVERS=BOUND)
class ExecutorTests(SimpleTestCase):
    def test_a_judge_with_tools_gets_its_bound_servers_and_carries_its_calls(self) -> None:
        client = FakeToolClient(JudgeVerdict(passed=True, reasoning="ok"))
        with patch("careerbench_runner.evals.executor.create_llm_client", return_value=client) as factory:
            verdict = async_to_sync(run_judge)("judge {{transcript}}", "hi", "anthropic", "claude-x", "high", TOOLS)
        factory.assert_called_once_with("anthropic", thinking_effort="high")
        servers = client.generate_structured_with_tools.await_args.args[3]
        self.assertEqual(servers, [{"name": "occupation_reference", **BOUND["occupation_reference"], "allow": TOOLS[0]["allow"]}])
        self.assertEqual(verdict.tool_calls, [CALL])
        client.aclose.assert_awaited_once()

    def test_a_judge_with_tools_runs_on_anthropic_only(self) -> None:
        with self.assertRaises(ValueError):
            async_to_sync(run_judge)("judge {{transcript}}", "hi", "openai", "gpt-x", None, TOOLS)

    @override_settings(JUDGE_TOOL_SERVERS={})
    def test_an_unbound_server_fails_the_call(self) -> None:
        with patch("careerbench_runner.evals.executor.create_llm_client", return_value=FakeToolClient(None)):
            with self.assertRaises(ValueError):
                async_to_sync(run_judge)("judge {{transcript}}", "hi", "anthropic", "claude-x", None, TOOLS)


class ToolEvalFixture:
    def setUp(self) -> None:
        super().setUp()
        target = Target.objects.create(name="t", interface="echo", url="https://x.test")
        self.job = SyntheticJob.objects.create(name="j", target=target, status=JobStatus.COMPLETED)
        persona = Persona.objects.create(user_persona="p", slug="p")
        self.tx = Transcript.objects.create(parent_job=self.job, persona=persona, status=TranscriptStatus.COMPLETED)
        self.tool_eval = EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="grounded", name="Grounded", content_hash="h",
            judge_body="Judge {{transcript}}", applicability_body="Applies? {{transcript}}",
            judge_tools=TOOLS, applicability_tools=TOOLS,
            judge_config={"type": "single", "model": "anthropic/claude-opus-4-6", "effort": "medium"},
        )
        self.plain_eval = EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="plain", name="Plain", content_hash="h", judge_body="Judge {{transcript}}",
        )


@override_settings(JUDGE_TOOL_SERVERS=BOUND)
class PairRecordingTests(ToolEvalFixture, TestCase):
    def run_pair(self) -> EvalResult:
        run = EvalRun.objects.create(
            name="r", synthetic_job=self.job, applicability_model="anthropic/claude-sonnet-4-6",
            judges=[{"provider": "anthropic", "model_identifier": "claude-opus-4-6", "effort": "medium"}],
        )
        EvalRunBuilder().create_stubs(run, [str(self.tx.uuid)], [str(self.tool_eval.content_id)])
        # Loaded the way the evals.run_pair task loads it.
        stub = EvalResult.objects.select_related("transcript", "eval_definition", "eval_run").get(eval_run=run)
        return EvalPairExecutor().execute(stub)

    def test_gate_and_judge_tool_calls_are_recorded_on_the_row(self) -> None:
        gate = ApplicabilityVerdict(applicable=True, reasoning="Has a job.")
        gate._tool_calls = [CALL]
        judge = JudgeVerdict(passed=True, reasoning="In the list.")
        judge._tool_calls = [CALL, CALL]
        with patch("careerbench_runner.evals.services.run_applicability", AsyncMock(return_value=gate)) as gate_call, \
                patch("careerbench_runner.evals.services.run_judge", AsyncMock(return_value=judge)) as judge_call:
            row = self.run_pair()
        self.assertEqual(gate_call.await_args.args[4], TOOLS)
        self.assertEqual(judge_call.await_args.args[5], TOOLS)
        self.assertEqual((row.passed, row.applicability_tool_calls, row.tool_calls), (True, [CALL], [CALL, CALL]))

    def test_a_failed_judge_keeps_the_calls_it_made(self) -> None:
        gate = ApplicabilityVerdict(applicable=True, reasoning="Has a job.")
        with patch("careerbench_runner.evals.services.run_applicability", AsyncMock(return_value=gate)), \
                patch("careerbench_runner.evals.services.run_judge", AsyncMock(side_effect=ToolLoopError("paused", [CALL]))):
            row = self.run_pair()
        self.assertEqual((row.error, row.passed, row.tool_calls), (True, None, [CALL]))
        self.assertEqual(row.reasoning, "Judge call or parse failed: paused")


class SubmissionGuardTests(ToolEvalFixture, TestCase):
    def submit(self, **fields):
        payload = EvalRunSubmissionSchema(eval_run_name="r", synthetic_job_id=self.job.uuid, **fields)
        with patch("careerbench_runner.evals.tasks.start_eval_run.delay"):
            return EvalRunSubmissionService().submit(payload, skip_gate=True)

    @override_settings(JUDGE_TOOL_SERVERS={})
    def test_a_named_eval_whose_server_is_unbound_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            self.submit(eval_ids=[self.tool_eval.content_id])
        self.assertIn("occupation_reference", str(ctx.exception))

    @override_settings(JUDGE_TOOL_SERVERS={})
    def test_all_evals_leaves_out_the_ones_that_cant_run_here(self) -> None:
        accepted = self.submit()
        self.assertEqual(accepted.evals_total, 1)
        self.assertEqual(EvalRun.objects.get(uuid=accepted.eval_run_id).tool_servers, {})

    @override_settings(JUDGE_TOOL_SERVERS=BOUND)
    def test_a_tool_eval_needs_anthropic_judges(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            self.submit(
                eval_ids=[self.tool_eval.content_id],
                judges=[{"provider": "anthropic", "model_identifier": "claude-opus-4-6"}, {"provider": "openai", "model_identifier": "gpt-4.1"}],
            )
        self.assertIn("anthropic", str(ctx.exception))

    @override_settings(JUDGE_TOOL_SERVERS=BOUND)
    def test_the_run_records_each_servers_url_and_never_its_token(self) -> None:
        accepted = self.submit(eval_ids=[self.tool_eval.content_id, self.plain_eval.content_id])
        self.assertEqual(accepted.evals_total, 2)
        run = EvalRun.objects.get(uuid=accepted.eval_run_id)
        self.assertEqual(run.tool_servers, {"occupation_reference": "https://mcp.example.org/"})


@override_settings(JUDGE_TOOL_SERVERS=BOUND)
class BatchModeTests(ToolEvalFixture, TestCase):
    def test_a_tool_eval_is_gated_and_judged_outside_the_batch(self) -> None:
        gate = ApplicabilityVerdict(applicable=True, reasoning="Has a job.")
        gate._tool_calls = [CALL]
        run = EvalRun.objects.create(
            name="r", synthetic_job=self.job, judge_mode=JudgeMode.BATCH, applicability_model="anthropic/claude-sonnet-4-6",
            judges=[{"provider": "anthropic", "model_identifier": "claude-opus-4-6"}],
        )
        batch_client = MagicMock()
        with patch("careerbench_runner.evals.batching.batch_client_for", return_value=batch_client), \
                patch("careerbench_runner.evals.batching.run_applicability", AsyncMock(return_value=gate)) as gate_call, \
                patch("careerbench_runner.evals.tasks.run_judge_row") as judge_task:
            start_eval_run(str(run.uuid), [str(self.tx.uuid)], [str(self.tool_eval.content_id)])
        batch_client.submit.assert_not_called()
        self.assertEqual(gate_call.await_args.args[4], TOOLS)
        row = EvalResult.objects.get(eval_run=run)
        judge_task.delay.assert_called_once_with(str(row.uuid))
        self.assertEqual((row.status, row.applicability_tool_calls), (EvalResultStatus.IN_PROGRESS, [CALL]))
