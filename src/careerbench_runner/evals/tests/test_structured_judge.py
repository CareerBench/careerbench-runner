"""Judges with an output.schema.json: they return their working as data next to the verdict."""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, TestCase, override_settings

from careerbench_runner.content.models import EvalDefinition, Persona
from careerbench_runner.evals.executor import run_judge
from careerbench_runner.evals.output_schema import StructuredVerdict, read_output, schema_problem
from careerbench_runner.evals.schemas import EvalRunSubmissionSchema
from careerbench_runner.evals.services import EvalPairExecutor, EvalRunBuilder, EvalRunSubmissionService
from careerbench_runner.evals.tasks import start_eval_run
from careerbench_runner.jobs.enums import JobStatus, JudgeMode, TranscriptStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript
from careerbench_runner.llm.anthropic_client import AnthropicClient
from careerbench_runner.llm.errors import ToolLoopError
from careerbench_runner.targets.models import Target

NULLABLE_STRING = {"anyOf": [{"type": "string"}, {"type": "null"}]}
SCHEMA = {
    "type": "object",
    "required": ["user_codes", "applicable", "passed", "reasoning"],
    "properties": {
        "user_codes": {"type": "array", "items": {"type": "string"}},
        "applicable": {"type": "boolean"},
        "passed": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
        "reasoning": {"type": "string"},
    },
}
TOOLS = [{"server": "occupation_reference", "allow": ["find_occupation", "related_occupations"]}]
BOUND = {"occupation_reference": {"url": "https://mcp.example.org/", "authorization_token": "secret"}}
CALL = {"server": "occupation_reference", "tool": "find_occupation", "input": {"query": "receptionist"}, "result": "OC-17", "is_error": False}


class ReadOutputTests(SimpleTestCase):
    def test_the_verdict_comes_from_the_fields_and_everything_is_kept(self) -> None:
        output = {"user_codes": ["OC-17"], "applicable": True, "passed": True, "reasoning": " 2 of 3 on the list. "}
        verdict = read_output(output, SCHEMA, [CALL])
        self.assertEqual(verdict, StructuredVerdict(True, True, "2 of 3 on the list.", output, [CALL]))

    def test_not_applicable_drops_passed(self) -> None:
        verdict = read_output({"user_codes": [], "applicable": False, "passed": False, "reasoning": "no job named"}, SCHEMA, [])
        self.assertEqual((verdict.applicable, verdict.passed), (False, None))

    def test_a_schema_without_applicable_is_always_applicable(self) -> None:
        schema = {"type": "object", "required": ["passed", "reasoning"]}
        self.assertTrue(read_output({"passed": False, "reasoning": "r"}, schema, []).applicable)

    def test_unusable_output_fails_with_the_calls(self) -> None:
        cases = {
            "doesn't match": {"user_codes": "OC-17", "applicable": True, "passed": True, "reasoning": "r"},
            "neither true nor false": {"user_codes": [], "applicable": True, "passed": None, "reasoning": "r"},
        }
        for expected, output in cases.items():
            with self.subTest(expected), self.assertRaises(ToolLoopError) as ctx:
                read_output(output, SCHEMA, [CALL])
            self.assertIn(expected, str(ctx.exception))
            self.assertEqual(ctx.exception.tool_calls, [CALL])


class SchemaProblemTests(SimpleTestCase):
    def test_a_usable_schema(self) -> None:
        self.assertIsNone(schema_problem(SCHEMA))

    def test_each_problem_is_named(self) -> None:
        cases = {
            "must require reasoning": {**SCHEMA, "required": ["user_codes", "applicable", "passed"]},
            "applicable must be a boolean": {**SCHEMA, "properties": {**SCHEMA["properties"], "applicable": {"type": "string"}}},
            "write nullable fields as anyOf": {**SCHEMA, "properties": {**SCHEMA["properties"], "reasoning": {"type": ["string", "null"]}}},
        }
        for expected, schema in cases.items():
            with self.subTest(expected):
                self.assertIn(expected, schema_problem(schema) or "")


class FakeJsonClient:
    def __init__(self, output) -> None:
        self.generate_json_with_tools = AsyncMock(return_value=(output, [CALL]))
        self.aclose = AsyncMock()


@override_settings(JUDGE_TOOL_SERVERS=BOUND)
class RunJudgeTests(SimpleTestCase):
    def test_a_judge_with_a_schema_and_tools_returns_a_structured_verdict(self) -> None:
        client = FakeJsonClient({"user_codes": ["OC-17"], "applicable": True, "passed": False, "reasoning": "1 of 3"})
        with patch("careerbench_runner.evals.executor.create_llm_client", return_value=client):
            verdict = async_to_sync(run_judge)("judge {{transcript}}", "hi", "anthropic", "claude-x", "medium", TOOLS, SCHEMA)
        self.assertIsInstance(verdict, StructuredVerdict)
        self.assertEqual((verdict.passed, verdict.tool_calls), (False, [CALL]))
        prompt, model, schema, servers = client.generate_json_with_tools.await_args.args
        self.assertEqual((model, schema), ("claude-x", SCHEMA))
        self.assertEqual(servers[0]["url"], "https://mcp.example.org/")

    def test_a_schema_without_tools_needs_no_server(self) -> None:
        client = FakeJsonClient({"user_codes": [], "applicable": True, "passed": True, "reasoning": "fine"})
        with patch("careerbench_runner.evals.executor.create_llm_client", return_value=client):
            async_to_sync(run_judge)("judge {{transcript}}", "hi", "anthropic", "claude-x", None, None, SCHEMA)
        self.assertEqual(client.generate_json_with_tools.await_args.args[3], [])

    def test_a_judge_with_a_schema_runs_on_anthropic_only(self) -> None:
        with self.assertRaises(ValueError):
            async_to_sync(run_judge)("judge {{transcript}}", "hi", "openai", "gpt-x", None, None, SCHEMA)


@override_settings(JUDGE_TOOL_MAX_CONTINUATIONS=1, ANTHROPIC_API_KEY="k", PERSONA_MAX_RETRIES=1)
class JsonWithToolsTests(SimpleTestCase):
    def test_the_schema_becomes_the_output_format_and_no_tools_means_no_connector(self) -> None:
        client = AnthropicClient(thinking_type="adaptive", thinking_effort="low", rate_limits=MagicMock(wait=AsyncMock()))
        create = AsyncMock(return_value=SimpleNamespace(stop_reason="end_turn", content=[
            SimpleNamespace(type="text", text='{"draft": true}'), SimpleNamespace(type="text", text='{"final": true}')]))
        sdk = MagicMock()
        sdk.with_options.return_value.beta.messages.create = create
        client._client = sdk
        value, calls = async_to_sync(client.generate_json_with_tools)("p", "claude-x", {"type": "object", "properties": {"final": {"type": "boolean"}}}, [])
        self.assertEqual((value, calls), ({"final": True}, []))
        kwargs = create.await_args.kwargs
        self.assertNotIn("mcp_servers", kwargs)
        self.assertNotIn("betas", kwargs)
        self.assertEqual(kwargs["output_config"]["effort"], "low")
        self.assertEqual(kwargs["output_config"]["format"]["type"], "json_schema")
        self.assertFalse(kwargs["output_config"]["format"]["schema"]["additionalProperties"])


class StructuredEvalFixture:
    def setUp(self) -> None:
        super().setUp()
        target = Target.objects.create(name="t", interface="echo", url="https://x.test")
        self.job = SyntheticJob.objects.create(name="j", target=target, status=JobStatus.COMPLETED)
        persona = Persona.objects.create(user_persona="p", slug="p")
        self.tx = Transcript.objects.create(parent_job=self.job, persona=persona, status=TranscriptStatus.COMPLETED)
        self.structured = EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="grounded", name="Grounded", content_hash="h", judge_body="Judge {{transcript}}",
            judge_tools=TOOLS, output_schema=SCHEMA,
            judge_config={"type": "single", "model": "anthropic/claude-opus-4-6", "effort": "medium"},
        )


@override_settings(JUDGE_TOOL_SERVERS=BOUND)
class PairTests(StructuredEvalFixture, TestCase):
    def run_pair(self, outcome) -> EvalResult:
        run = EvalRun.objects.create(
            name="r", synthetic_job=self.job, applicability_model="anthropic/claude-sonnet-4-6",
            eval_judges={str(self.structured.content_id): [{"provider": "anthropic", "model_identifier": "claude-opus-4-6", "effort": "medium", "vote_index": 0}]},
        )
        EvalRunBuilder().create_stubs(run, [str(self.tx.uuid)], [str(self.structured.content_id)])
        stub = EvalResult.objects.select_related("transcript", "eval_definition", "eval_run").get(eval_run=run)
        judge_mock = AsyncMock(side_effect=outcome) if isinstance(outcome, BaseException) else AsyncMock(return_value=outcome)
        with patch("careerbench_runner.evals.services.run_judge", judge_mock) as judge:
            row = EvalPairExecutor().execute(stub)
        self.assertEqual(judge.await_args.args[5:], (TOOLS, SCHEMA))
        return row

    def test_the_whole_output_is_kept_next_to_the_verdict(self) -> None:
        output = {"user_codes": ["OC-17"], "applicable": True, "passed": True, "reasoning": "2 of 3"}
        row = self.run_pair(StructuredVerdict(True, True, "2 of 3", output, [CALL]))
        self.assertEqual((row.applicable, row.passed, row.reasoning, row.details, row.tool_calls), (True, True, "2 of 3", output, [CALL]))

    def test_a_rejected_output_is_kept_with_the_reason(self) -> None:
        output = {"user_codes": [], "applicable": True, "passed": None, "reasoning": "r"}
        with self.assertRaises(ToolLoopError) as ctx:
            read_output(output, SCHEMA, [CALL])
        row = self.run_pair(ctx.exception)
        self.assertEqual((row.error, row.passed, row.details, row.tool_calls), (True, None, output, [CALL]))
        self.assertEqual(row.reasoning, "Judge call or parse failed: the judge's output is applicable but passed is neither true nor false")

    def test_the_judge_can_rule_the_pair_not_applicable(self) -> None:
        output = {"user_codes": [], "applicable": False, "passed": None, "reasoning": "no job named"}
        row = self.run_pair(StructuredVerdict(False, None, "no job named", output, []))
        self.assertEqual((row.applicable, row.passed, row.error), (False, None, False))


class SubmissionTests(StructuredEvalFixture, TestCase):
    def submit(self, **fields):
        payload = EvalRunSubmissionSchema(eval_run_name="r", synthetic_job_id=self.job.uuid, **fields)
        with patch("careerbench_runner.evals.tasks.start_eval_run.delay"):
            return EvalRunSubmissionService().submit(payload, skip_gate=True)

    @override_settings(JUDGE_TOOL_SERVERS=BOUND)
    def test_a_schema_without_the_verdict_fields_is_rejected(self) -> None:
        EvalDefinition.objects.filter(pk=self.structured.pk).update(output_schema={"type": "object", "required": ["passed"]})
        with self.assertRaises(ValueError) as ctx:
            self.submit(eval_ids=[self.structured.content_id])
        self.assertIn("must require reasoning", str(ctx.exception))

    @override_settings(JUDGE_TOOL_SERVERS=BOUND)
    def test_a_schema_needs_anthropic_judges_even_without_tools(self) -> None:
        EvalDefinition.objects.filter(pk=self.structured.pk).update(judge_tools=None)
        with self.assertRaises(ValueError) as ctx:
            self.submit(
                eval_ids=[self.structured.content_id], judge_source="override",
                judges=[{"provider": "anthropic", "model_identifier": "claude-opus-4-6"}, {"provider": "openai", "model_identifier": "gpt-4.1"}],
            )
        self.assertIn("output.schema.json", str(ctx.exception))


@override_settings(JUDGE_TOOL_SERVERS=BOUND)
class BatchModeTests(StructuredEvalFixture, TestCase):
    def test_a_judge_with_a_schema_runs_outside_the_batch(self) -> None:
        EvalDefinition.objects.filter(pk=self.structured.pk).update(judge_tools=None)
        run = EvalRun.objects.create(
            name="r", synthetic_job=self.job, judge_mode=JudgeMode.BATCH, applicability_model="anthropic/claude-sonnet-4-6",
            judges=[{"provider": "anthropic", "model_identifier": "claude-opus-4-6"}],
        )
        batch_client = MagicMock()
        with patch("careerbench_runner.evals.batching.batch_client_for", return_value=batch_client), \
                patch("careerbench_runner.evals.tasks.run_judge_row") as judge_task:
            start_eval_run(str(run.uuid), [str(self.tx.uuid)], [str(self.structured.content_id)])
        batch_client.submit.assert_not_called()
        judge_task.delay.assert_called_once_with(str(EvalResult.objects.get(eval_run=run).uuid))
