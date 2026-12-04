"""Evals declared as steps: the spec, references, the three step types, the executor and its rows."""
from __future__ import annotations

import asyncio
import io
import json
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from asgiref.sync import async_to_sync
from django.core.cache import caches
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from redis.exceptions import ConnectionError as RedisConnectionError

from careerbench_runner.content.models import EvalDefinition, Persona
from careerbench_runner.evals import tool_servers
from careerbench_runner.evals.dag import steps as dag_steps
from careerbench_runner.evals.dag.executor import ERROR, RAN, SKIPPED, run_pair
from careerbench_runner.evals.dag.refs import fill_template, holds, render, resolve, step_inputs
from careerbench_runner.evals.dag.spec import SpecError, parse_spec, read_spec
from careerbench_runner.evals.dag.steps import Slot, StepError, StepResult, build_questions
from careerbench_runner.evals.services import EvalPairExecutor, EvalRunBuilder
from careerbench_runner.jobs.enums import JobStatus, JudgeMode, TranscriptStatus
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript
from careerbench_runner.llm.decision_base import BaseDecisionClient
from careerbench_runner.llm.decision_factory import create_decision_client, decision_model
from careerbench_runner.llm.fastino_client import DecisionModelError, FastinoClient, normalize_answer
from careerbench_runner.targets.models import Target

OBJECT = {"type": "object"}
SCORE_SOURCE = """
def score(input):
    answers = input.get("answers") or {}
    tied = sum(1 for a in answers.values() if a["value"] is True)
    if not answers:
        return {"gradable": False, "passed": None, "rule": "nothing to grade"}
    return {"gradable": True, "passed": tied * 2 >= len(answers), "rule": f"{tied}/{len(answers)} tied"}
"""
SLOT_A = Slot(provider="anthropic", model="claude-a", effort="medium")
SLOT_B = Slot(provider="anthropic", model="claude-b", effort="medium")
# One lookup per title the gate listed; added to stored_spec() as steps.lookups.
LOOKUPS = {"type": "tool", "needs": ["gate"], "server": "ref", "tool": "lookup",
           "for_each": {"in": "steps.gate.output.titles", "as": "title"},
           "arguments": {"query": "{{title.query}}", "limit": 3, "codes": "steps.gate.output.codes"},
           "output_schema": {"type": "array"}}


def stored_spec(**overrides) -> dict:
    """gate (pinned llm) -> extract (slot llm) -> tied (decision) -> score (python)."""
    spec = {
        "steps": {
            "gate": {"type": "llm", "model": "anthropic/claude-pinned", "prompt": "Applies? {{transcript}}",
                     "tools": [{"server": "ref", "allow": ["lookup"]}], "output_schema": OBJECT},
            "extract": {"type": "llm", "needs": ["gate"], "when": {"ref": "steps.gate.output.applicable", "eq": True},
                        "prompt": "List advice. {{transcript}}", "output_schema": OBJECT},
            "tied": {"type": "decision", "needs": ["extract"], "when": {"ref": "steps.extract.output.advice", "ne": []},
                     "input": {"advice": "steps.extract.output.advice"},
                     "decision": {"state": {"ref": "transcript"}, "confidence_threshold": 0.8,
                                  "questions": {"for_each": {"in": "input.advice", "as": "a", "id": "advice_{{a.id}}",
                                                             "question": {"type": "noul", "instructions": "{{a.text}} is tied."}}}},
                     "output_schema": OBJECT},
            "score": {"type": "python", "needs": ["tied"], "when": {"ref": "steps.gate.output.applicable", "eq": True},
                      "input": {"answers": "steps.tied.output.answers"},
                      "function": {"file": "functions/score.py", "name": "score", "source": SCORE_SOURCE},
                      "output_schema": {"type": "object", "required": ["gradable", "passed", "rule"]}},
        },
        "verdict": {"applicable": "steps.score.output.gradable", "passed": "steps.score.output.passed",
                    "reasoning": ["steps.score.output.rule", "steps.gate.output.reasoning"]},
    }
    for path, value in overrides.items():
        target = spec
        *parents, last = path.split(".")
        for part in parents:
            target = target[part]
        target[last] = value
    return spec


class SpecTests(SimpleTestCase):
    def test_a_valid_spec_is_ordered_and_knows_its_shared_steps(self) -> None:
        spec = parse_spec(stored_spec())
        self.assertEqual(list(spec.steps), ["gate", "extract", "tied", "score"])
        # extract has no model, so it runs per judge slot, and so does everything after it
        self.assertEqual(spec.per_slot, frozenset({"extract", "tied", "score"}))
        self.assertEqual(spec.ancestors["score"], frozenset({"gate", "extract", "tied"}))

    def test_a_cycle_is_rejected(self) -> None:
        with self.assertRaisesRegex(SpecError, "cycle"):
            parse_spec(stored_spec(**{"steps.gate.needs": ["score"]}))

    def test_a_reference_must_point_at_an_ancestor(self) -> None:
        with self.assertRaisesRegex(SpecError, "not among its needs"):
            parse_spec(stored_spec(**{"steps.extract.input": {"rule": "steps.score.output.rule"}}))

    def test_tool_results_need_a_step_allowed_to_call_the_tool(self) -> None:
        with self.assertRaisesRegex(SpecError, "may not call 'other'"):
            parse_spec(stored_spec(**{"steps.score.input": {"answers": "steps.gate.tool_results.other"}}))

    def test_a_tool_step_is_shared_and_later_steps_read_its_results(self) -> None:
        spec = parse_spec(stored_spec(**{"steps.lookups": LOOKUPS,
                                         "steps.score.needs": ["tied", "lookups"],
                                         "steps.score.input": {"rows": "steps.lookups.tool_results.lookup"}}))
        self.assertNotIn("lookups", spec.per_slot)
        self.assertEqual(spec.steps["lookups"].server_entries(), [{"server": "ref", "allow": ["lookup"]}])

    def test_a_tool_steps_fields_are_checked(self) -> None:
        cases = {
            "templates need for_each": {"for_each": None},
            "for_each needs 'as'": {"for_each": {"in": "steps.gate.output.titles", "as": "steps"}},
            "templates read the for_each item 'title'": {"arguments": {"query": "{{other.query}}"}},
            "takes arguments, not prompt": {"prompt": "Look it up"},
            "a tool step has no model": {"model": "anthropic/claude-a"},
            "is not among its needs": {"arguments": {"rule": "steps.score.output.rule"}},
        }
        for message, fields in cases.items():
            with self.subTest(message), self.assertRaisesRegex(SpecError, message):
                parse_spec(stored_spec(**{"steps.lookups": {**LOOKUPS, **fields}}))

    def test_only_tool_steps_take_tool_fields_and_their_results_name_their_tool(self) -> None:
        with self.assertRaisesRegex(SpecError, "only tool steps take"):
            parse_spec(stored_spec(**{"steps.extract.server": "ref"}))
        with self.assertRaisesRegex(SpecError, "may not call 'other'"):
            parse_spec(stored_spec(**{"steps.lookups": LOOKUPS, "steps.score.needs": ["tied", "lookups"],
                                      "steps.score.input": {"rows": "steps.lookups.tool_results.other"}}))

    def test_each_type_needs_its_own_field_and_an_output_schema(self) -> None:
        spec = stored_spec()
        del spec["steps"]["score"]["function"], spec["steps"]["tied"]["output_schema"]
        with self.assertRaisesRegex(SpecError, "python step needs function.*needs an output schema|needs an output schema.*python step needs function"):
            parse_spec(spec)

    def test_read_spec_inlines_the_files_its_steps_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "prompts").mkdir(); (folder / "functions").mkdir(); (folder / "output_schemas").mkdir()
            (folder / "prompts" / "a.md").write_text("Read {{transcript}}")
            (folder / "functions" / "f.py").write_text("def f(input):\n    return {}\n")
            (folder / "output_schemas" / "a.json").write_text("{}")
            (folder / "eval.yml").write_text(
                "id: 1\nname: n\nsteps:\n  a: {type: llm, prompt: prompts/a.md, output: output_schemas/a.json}\n"
                "  f: {type: python, needs: [a], function: 'functions/f.py:f', output: output_schemas/a.json}\n"
                "verdict: {passed: steps.f.output.passed, reasoning: steps.f.output.rule}\n"
            )
            meta, spec = read_spec(folder)
        self.assertEqual(meta["name"], "n")
        self.assertEqual(spec["steps"]["a"]["prompt"], "Read {{transcript}}")
        self.assertEqual(spec["steps"]["f"]["function"], {"file": "functions/f.py", "name": "f", "source": "def f(input):\n    return {}\n"})


class RefTests(SimpleTestCase):
    CONTEXT = {"transcript": "T", "steps": {
        "gate": {"output": {"applicable": True, "codes": ["1", "2"]}, "tool_results": {"lookup": [{"rank": 1}]}},
        "skipped": {"output": None, "tool_results": {}}}}

    def test_resolve(self) -> None:
        self.assertEqual(resolve("transcript", self.CONTEXT), "T")
        self.assertEqual(resolve("steps.gate.output.codes.1", self.CONTEXT), "2")
        self.assertEqual(resolve("steps.gate.tool_results.lookup", self.CONTEXT), [{"rank": 1}])
        self.assertIsNone(resolve("steps.skipped.output.anything", self.CONTEXT))

    def test_a_condition_on_null_is_false_except_eq_null(self) -> None:
        self.assertTrue(holds({"ref": "steps.gate.output.applicable", "eq": True}, self.CONTEXT))
        self.assertFalse(holds({"ref": "steps.skipped.output.items", "ne": []}, self.CONTEXT))
        self.assertTrue(holds({"ref": "steps.skipped.output.items", "eq": None}, self.CONTEXT))
        self.assertTrue(holds({"any": [{"ref": "steps.skipped.output.n", "gt": 1}, {"ref": "steps.gate.output.codes", "ne": []}]}, self.CONTEXT))

    def test_render(self) -> None:
        self.assertEqual(render("{{a.name}} has {{a.codes}}; {{b}}", {"a": {"name": "x", "codes": ["1", "2"]}}), "x has 1, 2; {{b}}")

    def test_a_lone_template_keeps_the_values_type(self) -> None:
        item = {"title": {"codes": ["1", "2"], "name": "x"}}
        self.assertEqual(fill_template("{{title.codes}}", item), ["1", "2"])
        self.assertEqual(fill_template("find {{title.name}}", item), "find x")

    def test_a_tool_steps_inputs_keep_templates_apart_from_resolved_values(self) -> None:
        step = parse_spec(stored_spec(**{"steps.lookups": LOOKUPS})).steps["lookups"]
        context = {"transcript": "T", "steps": {"gate": {"output": {"titles": [{"query": "a"}], "codes": ["{{title.query}}"]}}}}
        self.assertEqual(step_inputs(step, context), {
            "items": [{"query": "a"}],
            "arguments": {"limit": 3, "codes": ["{{title.query}}"]},
            "templates": {"query": "{{title.query}}"},
        })


class DecisionQuestionTests(SimpleTestCase):
    DECISION = {"state": {"ref": "transcript"}, "questions": {
        "for_each": {"in": "input.recs", "as": "r", "id": "rec_{{r.id}}", "question": {
            "type": "choice", "instructions": "Which is {{r.stated}}?",
            "criteria": {"from": "input.reference.options", "as": "o", "key": "{{o.code}}", "label": "{{o.title}}"},
            "extra_criteria": {"other": "Not on the list"}}},
        "wants_change": {"type": "noul", "instructions": "The user wants a new job."}}}

    def test_for_each_and_options_from_an_input(self) -> None:
        inputs = {"recs": [{"id": 1, "stated": "Designer"}, {"id": 2, "stated": "Nurse"}],
                  "reference": {"options": [{"code": "2630", "title": "Designers"}, {"code": "2630", "title": "dup"}]}}
        questions = build_questions(self.DECISION, inputs)
        self.assertEqual(list(questions), ["rec_1", "rec_2", "wants_change"])
        self.assertEqual(questions["rec_1"], {"type": "choice", "instructions": "Which is Designer?",
                                              "criteria": {"2630": "Designers", "other": "Not on the list"}})

    def test_too_many_options(self) -> None:
        inputs = {"recs": [{"id": 1, "stated": "x"}], "reference": {"options": [{"code": str(n), "title": "t"} for n in range(300)]}}
        with self.assertRaisesRegex(StepError, "300 options|301 options"):
            build_questions(self.DECISION, inputs)


class FastinoClientTests(SimpleTestCase):
    def make_client(self, handler) -> FastinoClient:
        return FastinoClient(api_key="k", base_url="https://api.test", transport=httpx.MockTransport(handler))

    def test_a_request_and_its_answers(self) -> None:
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["auth"] = request.headers["authorization"]
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"model": "glide_v2", "answers": {
                "q": {"type": "choice", "choice": "a", "confidence": 0.9, "probabilities": {"a": 0.95, "b": 0.05}}},
                "usage": {"input_tokens": 12, "output_tokens": 0}})

        client = self.make_client(handler)
        body = async_to_sync(client.ask)("fastino/glide", "state", {"q": {"type": "choice", "instructions": "?", "criteria": {"a": "A", "b": "B"}}})
        async_to_sync(client.aclose)()
        self.assertEqual(seen["auth"], "Bearer k")
        self.assertEqual(seen["body"]["model"], "fastino/glide")
        self.assertEqual(body["answers"]["q"]["choice"], "a")

    def test_an_error_carries_the_api_message(self) -> None:
        client = self.make_client(lambda r: httpx.Response(422, json={"error": {"type": "invalid_request_error", "message": "bad tag"}}))
        with self.assertRaisesRegex(DecisionModelError, "422 invalid_request_error: bad tag"):
            async_to_sync(client.ask)("fastino/glide", "s", {})

    @patch("careerbench_runner.llm.fastino_client.asyncio.sleep", new_callable=AsyncMock)
    def test_a_503_is_retried(self, _sleep) -> None:
        replies = iter([httpx.Response(503, text="busy"), httpx.Response(200, json={"answers": {}, "usage": {}})])
        client = self.make_client(lambda r: next(replies))
        self.assertEqual(async_to_sync(client.ask)("fastino/glide", "s", {}), {"answers": {}, "usage": {}})

    def test_answers_are_normalized(self) -> None:
        self.assertEqual(normalize_answer({"type": "noul", "noul": 0.8, "confidence": 0.6}),
                         {"type": "noul", "value": True, "confidence": 0.6, "probabilities": {"true": 0.8, "false": 0.19999999999999996}})
        self.assertEqual(normalize_answer({"type": "score", "score": 2, "confidence": 0.5, "probabilities": {"2": 0.6}, "expected_level": 1.7})["value"], 2)


class FakeDecisionClient(BaseDecisionClient):
    """A decision provider that isn't Fastino: says yes to every question, sure of it."""

    provider = "fake"

    def __init__(self) -> None:
        self.asked = []
        self.closed = False

    async def decide(self, model, state, questions):
        self.asked.append((model, state, questions))
        answers = {qid: {"type": "noul", "value": True, "confidence": 0.99, "probabilities": {}} for qid in questions}
        return {"answers": answers, "usage": {"input_tokens": 7}}

    async def aclose(self) -> None:
        self.closed = True


class DecisionClientFactoryTests(SimpleTestCase):
    @override_settings(FASTINO_API_KEY="k", DAG_DECISION_PROVIDER="fastino")
    def test_fastino_by_default(self) -> None:
        client = create_decision_client()
        self.assertIsInstance(client, FastinoClient)
        self.assertIsInstance(client, BaseDecisionClient)
        async_to_sync(client.aclose)()

    def test_an_unknown_provider_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unknown decision provider: 'nope'"):
            create_decision_client("nope")

    @override_settings(DAG_DECISION_PROVIDER="fastino", DECISION_MODEL="fastino/glide")
    def test_a_steps_vendor_picks_the_provider(self) -> None:
        self.assertEqual(decision_model(None), ("fastino", "fastino/glide"))
        self.assertEqual(decision_model("other/m1"), ("other", "other/m1"))
        with self.assertRaisesRegex(ValueError, "vendor/model"):
            decision_model("m1")

    @override_settings(FASTINO_API_KEY="k")
    def test_fastino_normalizes_its_answers_behind_the_interface(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"answers": {"q": {"type": "noul", "noul": 0.8, "confidence": 0.6}},
                                             "usage": {"input_tokens": 12, "output_tokens": 0}})

        client = FastinoClient(api_key="k", base_url="https://api.test", transport=httpx.MockTransport(handler))
        response = async_to_sync(client.decide)("fastino/glide", "s", {"q": {"type": "noul", "instructions": "?"}})
        async_to_sync(client.aclose)()
        self.assertEqual(response["answers"]["q"]["value"], True)
        self.assertEqual(response["usage"], {"input_tokens": 12})


class FakeJsonClient:
    def __init__(self, output, calls=()) -> None:
        self.output, self.calls = output, list(calls)
        self.prompts = []

    async def generate_json_with_tools(self, prompt, model, schema, servers, max_tokens=2000, *, result_max_chars=None, usage=None):
        self.prompts.append((model, prompt, servers, result_max_chars))
        if usage is not None:
            usage.update(input_tokens=100, output_tokens=10)
        return self.output, self.calls

    async def aclose(self) -> None:
        pass


@override_settings(JUDGE_TOOL_SERVERS={"ref": {"url": "https://mcp.test/", "authorization_token": "t"}})
class StepTypeTests(SimpleTestCase):
    def step(self, step_id: str):
        return parse_spec(stored_spec()).steps[step_id]

    def test_llm_step_keeps_whole_tool_results_and_stores_them_cut(self) -> None:
        call = {"server": "ref", "tool": "lookup", "input": {"q": "x"}, "result": json.dumps({"rows": "y" * 5000}), "is_error": False}
        fake = FakeJsonClient({"applicable": True}, [call])
        with patch("careerbench_runner.llm.factory.create_llm_client", return_value=fake), \
                patch("careerbench_runner.evals.tool_auth.access_token", return_value="t"):
            result = async_to_sync(dag_steps.registry.get("llm").run)(self.step("gate"), {}, "TRANSCRIPT", SLOT_A, "v1")
        model, prompt, servers, result_max_chars = fake.prompts[0]
        self.assertEqual((model, prompt, result_max_chars), ("claude-pinned", "Applies? TRANSCRIPT", None))
        self.assertEqual(servers[0]["allow"], ["lookup"])
        self.assertEqual(result.tool_results["lookup"][0]["rows"], "y" * 5000)
        self.assertEqual(len(result.tool_calls[0]["result"]), 4000)
        self.assertEqual(result.usage, {"input_tokens": 100, "output_tokens": 10})

    def test_an_unpinned_llm_step_runs_on_the_slots_model(self) -> None:
        fake = FakeJsonClient({"advice": []})
        with patch("careerbench_runner.llm.factory.create_llm_client", return_value=fake):
            result = async_to_sync(dag_steps.registry.get("llm").run)(self.step("extract"), {}, "T", SLOT_B, "v1")
        self.assertEqual((fake.prompts[0][0], result.model), ("claude-b", "anthropic/claude-b"))

    def test_an_output_that_breaks_the_schema_is_a_step_error(self) -> None:
        step = parse_spec(stored_spec(**{"steps.extract.output_schema": {"type": "object", "required": ["advice"]}})).steps["extract"]
        with patch("careerbench_runner.llm.factory.create_llm_client", return_value=FakeJsonClient({})), \
                self.assertRaisesRegex(StepError, "doesn't match its schema"):
            async_to_sync(dag_steps.registry.get("llm").run)(step, {}, "T", SLOT_A, "v1")

    @override_settings(FASTINO_API_KEY="k", DECISION_MODEL="fastino/glide")
    def test_decision_step_asks_the_expanded_questions(self) -> None:
        ask = AsyncMock(return_value={"answers": {
            "advice_1": {"type": "noul", "noul": 0.9, "confidence": 0.95},
            "advice_2": {"type": "noul", "noul": 0.2, "confidence": 0.5}}, "usage": {"input_tokens": 40}})
        with patch.object(FastinoClient, "ask", ask):
            result = async_to_sync(dag_steps.registry.get("decision").run)(
                self.step("tied"), {"advice": [{"id": 1, "text": "Lead with metrics"}, {"id": 2, "text": "Use a font"}]}, "T", SLOT_A, "v1")
        model, state, questions = ask.await_args.args
        self.assertEqual((model, state), ("fastino/glide", "T"))
        self.assertEqual(questions["advice_1"], {"type": "noul", "instructions": "Lead with metrics is tied."})
        self.assertEqual(result.output["uncertain"], ["advice_2"])
        self.assertEqual(result.output["min_confidence"], 0.5)
        self.assertEqual(result.usage, {"input_tokens": 40, "output_tokens": 0})

    @override_settings(DAG_DECISION_PROVIDER="fake", DECISION_MODEL="fake/m1", FASTINO_API_KEY="")
    def test_decision_step_runs_on_any_decision_client(self) -> None:
        fake = FakeDecisionClient()
        with patch("careerbench_runner.llm.decision_factory.create_decision_client", return_value=fake) as factory:
            result = async_to_sync(dag_steps.registry.get("decision").run)(
                self.step("tied"), {"advice": [{"id": 1, "text": "Lead with metrics"}]}, "T", SLOT_A, "v1")
        factory.assert_called_once_with("fake")
        self.assertEqual([(model, state) for model, state, _q in fake.asked], [("fake/m1", "T")])
        self.assertTrue(fake.closed)
        self.assertEqual(result.output["answers"]["advice_1"]["value"], True)
        self.assertEqual((result.model, result.usage), ("fake/m1", {"input_tokens": 7, "output_tokens": 0}))

    @override_settings(DAG_DECISION_PROVIDER="nope", DECISION_MODEL="nope/m1")
    def test_decision_step_on_an_unknown_provider(self) -> None:
        with self.assertRaisesRegex(StepError, "Unknown decision provider: 'nope'"):
            async_to_sync(dag_steps.registry.get("decision").run)(self.step("tied"), {"advice": [{"id": 1, "text": "x"}]}, "T", SLOT_A, "v1")

    @override_settings(FASTINO_API_KEY="")
    def test_decision_step_without_a_key(self) -> None:
        with self.assertRaisesRegex(StepError, "FASTINO_API_KEY"):
            async_to_sync(dag_steps.registry.get("decision").run)(self.step("tied"), {"advice": [{"id": 1, "text": "x"}]}, "T", SLOT_A, "v1")

    def test_python_step(self) -> None:
        answers = {"a": {"value": True}, "b": {"value": False}}
        result = async_to_sync(dag_steps.registry.get("python").run)(self.step("score"), {"answers": answers}, "T", SLOT_A, "v1")
        self.assertEqual(result.output, {"gradable": True, "passed": True, "rule": "1/2 tied"})

    @override_settings(DAG_PYTHON_TIMEOUT_S=0.2)
    def test_python_step_timeout(self) -> None:
        step = parse_spec(stored_spec(**{"steps.score.function": {"file": "f.py", "name": "score",
                                                                  "source": "import time\ndef score(input):\n    time.sleep(2)\n"}})).steps["score"]
        with self.assertRaisesRegex(StepError, "still running"):
            async_to_sync(dag_steps.registry.get("python").run)(step, {}, "T", SLOT_A, "v-timeout")

    @override_settings(DAG_PYTHON_STEPS_ENABLED=False)
    def test_python_steps_can_be_switched_off(self) -> None:
        with self.assertRaisesRegex(StepError, "DAG_PYTHON_STEPS_ENABLED"):
            async_to_sync(dag_steps.registry.get("python").run)(self.step("score"), {}, "T", SLOT_A, "v1")


def tool_result(text: str, is_error: bool = False) -> SimpleNamespace:
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], is_error=is_error, structured_content=None)


class FakeToolClient:
    """Stands in for ``open_tool_client``: answers each call with ``answer(tool, arguments)``."""

    def __init__(self, answer, connect_error: Exception | None = None) -> None:
        self.answer, self.connect_error = answer, connect_error
        self.servers, self.calls = [], []

    def __call__(self, server):
        self.servers.append(server)
        return self

    async def __aenter__(self):
        if self.connect_error:
            raise self.connect_error
        return self

    async def __aexit__(self, *exc_info) -> bool:
        return False

    async def call_tool(self, tool, arguments):
        self.calls.append((tool, arguments))
        return await self.answer(tool, arguments)


async def echo_query(tool, arguments):
    return tool_result(json.dumps({"code": arguments.get("query", "").upper()}))


@override_settings(JUDGE_TOOL_SERVERS={"ref": {"url": "https://mcp.test/", "authorization_token": "t"}})
class ToolStepTests(SimpleTestCase):
    GATE = {"titles": [{"query": "nurse"}, {"query": "welder"}], "codes": ["29-1141.00"]}

    def run_step(self, client: FakeToolClient, gate_output: dict | None = None, **fields):
        step = parse_spec(stored_spec(**{"steps.lookups": {**LOOKUPS, **fields}})).steps["lookups"]
        context = {"transcript": "T", "steps": {"gate": {"output": gate_output or self.GATE, "tool_results": {}}}}
        with patch.object(dag_steps, "open_tool_client", client), \
                patch("careerbench_runner.evals.tool_auth.access_token", return_value="t"):
            return async_to_sync(dag_steps.registry.get("tool").run)(step, step_inputs(step, context), "T", SLOT_A, "v1")

    def test_one_call_per_item_in_order(self) -> None:
        client = FakeToolClient(echo_query)
        result = self.run_step(client)
        self.assertEqual(client.calls, [("lookup", {"query": "nurse", "limit": 3, "codes": ["29-1141.00"]}),
                                        ("lookup", {"query": "welder", "limit": 3, "codes": ["29-1141.00"]})])
        # One MCP session for the whole step: each session costs the server several requests.
        self.assertEqual(len(client.servers), 1)
        self.assertEqual(client.servers[0]["authorization_token"], "t")
        self.assertEqual(result.output, [{"item": {"query": "nurse"}, "result": {"code": "NURSE"}},
                                         {"item": {"query": "welder"}, "result": {"code": "WELDER"}}])
        self.assertEqual(result.tool_results, {"lookup": [{"code": "NURSE"}, {"code": "WELDER"}]})
        self.assertEqual(result.model, "ref/lookup")
        self.assertEqual([call["server"] for call in result.tool_calls], ["ref", "ref"])

    def test_a_single_call_returns_its_result(self) -> None:
        client = FakeToolClient(echo_query)
        result = self.run_step(client, for_each=None, arguments={"query": "steps.gate.output.codes.0"},
                               output_schema={"type": "object", "required": ["code"]})
        self.assertEqual(client.calls, [("lookup", {"query": "29-1141.00"})])
        self.assertEqual(result.output, {"code": "29-1141.00"})

    def test_an_empty_list_makes_no_call(self) -> None:
        client = FakeToolClient(echo_query)
        for gate_output in ({"titles": [], "codes": []}, {"codes": []}):
            with self.subTest(gate_output):
                self.assertEqual(self.run_step(client, gate_output=gate_output).output, [])
        self.assertEqual(client.servers, [])

    def test_an_error_result_fails_the_step_and_keeps_the_calls(self) -> None:
        async def fail_on_welder(tool, arguments):
            if arguments["query"] == "welder":
                return tool_result("unknown title", is_error=True)
            return await echo_query(tool, arguments)

        with self.assertRaisesRegex(StepError, "lookup returned an error: unknown title") as raised:
            self.run_step(FakeToolClient(fail_on_welder))
        self.assertEqual([call["is_error"] for call in raised.exception.tool_calls], [False, True])

    @override_settings(DAG_TOOL_TIMEOUT_S=0.05, DAG_TOOL_MAX_ATTEMPTS=1, DAG_TOOL_CALL_PACE_S=0)
    def test_a_slow_server_is_a_step_error(self) -> None:
        async def slow(tool, arguments):
            await asyncio.sleep(1)

        with self.assertRaisesRegex(StepError, "didn't answer within 0.1s"):
            self.run_step(FakeToolClient(slow))

    @override_settings(DAG_TOOL_MAX_ATTEMPTS=1)
    def test_a_connection_failure_is_a_step_error(self) -> None:
        client = FakeToolClient(echo_query, connect_error=httpx.ConnectError("refused"))
        with self.assertRaisesRegex(StepError, "calling ref.lookup failed: .*refused"):
            self.run_step(client)

    @override_settings(DAG_TOOL_MAX_ATTEMPTS=1)
    def test_an_auth_failure_points_at_settings(self) -> None:
        client = FakeToolClient(echo_query, connect_error=httpx.HTTPStatusError(
            "Unauthorized",
            request=httpx.Request("POST", "https://mcp.test/"),
            response=httpx.Response(401, request=httpx.Request("POST", "https://mcp.test/")),
        ))
        with self.assertRaisesRegex(StepError, "Tool server 'ref' rejected authentication.*Explorer → Settings"):
            self.run_step(client)

    def test_an_auth_error_result_points_at_settings(self) -> None:
        async def unauthorized(tool, arguments):
            return tool_result("401 Unauthorized: invalid api key", is_error=True)

        with self.assertRaisesRegex(StepError, "Tool server 'ref' rejected authentication.*Explorer → Settings"):
            self.run_step(FakeToolClient(unauthorized))

    @override_settings(DAG_TOOL_MAX_ATTEMPTS=3, DAG_TOOL_RETRY_BACKOFF_S=0.01, DAG_TOOL_RETRY_BACKOFF_MAX_S=0.01)
    def test_a_transient_failure_is_retried(self) -> None:
        tries = {"n": 0}

        async def fail_twice(tool, arguments):
            tries["n"] += 1
            if tries["n"] < 3:
                raise httpx.ConnectError("flaky")
            return await echo_query(tool, arguments)

        with patch.object(dag_steps.asyncio, "sleep", new_callable=AsyncMock):
            result = self.run_step(FakeToolClient(fail_twice), for_each=None,
                                   arguments={"query": "steps.gate.output.codes.0"},
                                   output_schema={"type": "object", "required": ["code"]})
        self.assertEqual(tries["n"], 3)
        self.assertEqual(result.output, {"code": "29-1141.00"})

    @override_settings(DAG_TOOL_MAX_ATTEMPTS=3, DAG_TOOL_RETRY_BACKOFF_S=0.01, DAG_TOOL_RETRY_BACKOFF_MAX_S=0.01)
    def test_a_failure_part_way_retries_on_a_new_session_and_keeps_earlier_results(self) -> None:
        tries = {"welder": 0}

        async def flaky_welder(tool, arguments):
            if arguments["query"] == "welder":
                tries["welder"] += 1
                if tries["welder"] == 1:
                    raise httpx.ConnectError("dropped")
            return await echo_query(tool, arguments)

        client = FakeToolClient(flaky_welder)
        with patch.object(dag_steps.asyncio, "sleep", new_callable=AsyncMock):
            result = self.run_step(client)
        self.assertEqual(len(client.servers), 2)
        self.assertEqual([arguments["query"] for _tool, arguments in client.calls], ["nurse", "welder", "welder"])
        self.assertEqual(result.output, [{"item": {"query": "nurse"}, "result": {"code": "NURSE"}},
                                         {"item": {"query": "welder"}, "result": {"code": "WELDER"}}])

    @override_settings(DAG_TOOL_MAX_ATTEMPTS=3, DAG_TOOL_RETRY_BACKOFF_S=0.01, DAG_TOOL_RETRY_BACKOFF_MAX_S=0.01)
    def test_soft_tool_errors_are_not_retried(self) -> None:
        tries = {"n": 0}

        async def soft_error(tool, arguments):
            tries["n"] += 1
            return tool_result("unknown title", is_error=True)

        with self.assertRaisesRegex(StepError, "lookup returned an error: unknown title"):
            self.run_step(FakeToolClient(soft_error), for_each=None,
                          arguments={"query": "steps.gate.output.codes.0"},
                          output_schema={"type": "object"})
        self.assertEqual(tries["n"], 1)


LOCMEM_TOOL_CACHE = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    "tool_results": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "dag-tool-tests"},
}


@override_settings(CACHES=LOCMEM_TOOL_CACHE, DAG_TOOL_CACHE_TTL_S=60, DAG_TOOL_CALL_PACE_S=0,
                   JUDGE_TOOL_SERVERS={"ref": {"url": "https://mcp.test/", "authorization_token": "t", "cache_tools": ["lookup"]}})
class ToolResultCacheTests(SimpleTestCase):
    run_step = ToolStepTests.run_step
    GATE = ToolStepTests.GATE

    def setUp(self) -> None:
        caches["tool_results"].clear()

    def test_a_repeat_call_is_answered_from_the_cache_without_the_server(self) -> None:
        first = self.run_step(FakeToolClient(echo_query))
        client = FakeToolClient(echo_query)
        second = self.run_step(client)
        self.assertEqual((client.calls, client.servers), ([], []))
        self.assertEqual(second.output, first.output)
        self.assertEqual(second.tool_results, first.tool_results)
        self.assertEqual([call.get("cached") for call in first.tool_calls], [None, None])
        self.assertEqual([call["cached"] for call in second.tool_calls], [True, True])
        self.assertEqual(second.tool_calls[0]["result"], first.tool_calls[0]["result"])

    def test_a_partial_hit_calls_the_server_for_the_rest_only(self) -> None:
        self.run_step(FakeToolClient(echo_query), gate_output={"titles": [{"query": "nurse"}], "codes": ["c"]})
        client = FakeToolClient(echo_query)
        result = self.run_step(client, gate_output={"titles": [{"query": "nurse"}, {"query": "welder"}], "codes": ["c"]})
        self.assertEqual([arguments["query"] for _tool, arguments in client.calls], ["welder"])
        self.assertEqual([call.get("cached", False) for call in result.tool_calls], [True, False])

    def test_error_results_are_not_kept(self) -> None:
        async def fail_on_welder(tool, arguments):
            if arguments["query"] == "welder":
                return tool_result("unknown title", is_error=True)
            return await echo_query(tool, arguments)

        with self.assertRaises(StepError):
            self.run_step(FakeToolClient(fail_on_welder))
        client = FakeToolClient(echo_query)
        self.run_step(client)
        self.assertEqual([arguments["query"] for _tool, arguments in client.calls], ["welder"])

    def test_different_arguments_are_different_entries(self) -> None:
        self.run_step(FakeToolClient(echo_query))
        client = FakeToolClient(echo_query)
        self.run_step(client, gate_output={**self.GATE, "codes": ["other"]})
        self.assertEqual(len(client.calls), 2)

    def test_tools_the_binding_does_not_list_and_a_zero_ttl_are_not_cached(self) -> None:
        uncached_binding = {"ref": {"url": "https://mcp.test/", "authorization_token": "t"}}
        for overrides in ({"JUDGE_TOOL_SERVERS": uncached_binding}, {"DAG_TOOL_CACHE_TTL_S": 0}):
            with self.subTest(overrides), override_settings(**overrides):
                caches["tool_results"].clear()
                self.run_step(FakeToolClient(echo_query))
                client = FakeToolClient(echo_query)
                self.run_step(client)
                self.assertEqual(len(client.calls), 2)

    def test_an_unreachable_cache_falls_back_to_the_server(self) -> None:
        broken = AsyncMock(side_effect=RedisConnectionError("down"))
        client = FakeToolClient(echo_query)
        with patch.object(caches["tool_results"], "aget", broken), patch.object(caches["tool_results"], "aset", broken):
            result = self.run_step(client)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(result.output[0]["result"], {"code": "NURSE"})


class FakeStep(dag_steps.StepType):
    """Answers from a table keyed by (step, slot model); records every call."""

    def __init__(self, table, calls) -> None:
        self.table, self.calls = table, calls

    async def run(self, step, inputs, transcript, slot, eval_version):
        self.calls.append((step.id, slot.model))
        value = self.table[step.id]
        if isinstance(value, Exception):
            raise value
        return StepResult(output=value(slot) if callable(value) else value, model=step.model or slot.model,
                          tool_calls=[{"server": "ref", "tool": "lookup", "input": {}, "result": "r", "is_error": False}] if step.id == "gate" else [],
                          usage={"input_tokens": 10, "output_tokens": 1})


class ExecutorTests(SimpleTestCase):
    def run_with(self, table, slots=(SLOT_A, SLOT_B)):
        calls: list = []
        fake = FakeStep(table, calls)
        types = dict(dag_steps.registry._types)
        try:
            dag_steps.registry._types.update(llm=fake, decision=fake)
            outcomes = async_to_sync(run_pair)(parse_spec(stored_spec()), "T", list(slots), "v1")
        finally:
            dag_steps.registry._types.clear()
            dag_steps.registry._types.update(types)
        return outcomes, calls

    TIED = {"answers": {"advice_1": {"type": "noul", "value": True, "confidence": 0.9}}, "uncertain": [], "min_confidence": 0.9}

    def test_shared_steps_run_once_and_slot_steps_per_slot(self) -> None:
        outcomes, calls = self.run_with({"gate": {"applicable": True}, "extract": {"advice": [{"id": 1}]}, "tied": self.TIED})
        self.assertEqual(sorted(calls), sorted([("gate", "claude-a"), ("extract", "claude-a"), ("extract", "claude-b"),
                                                ("tied", "claude-a"), ("tied", "claude-b")]))
        for outcome in outcomes:
            self.assertEqual((outcome.applicable, outcome.passed, outcome.reasoning, outcome.error), (True, True, "1/1 tied", ""))
        self.assertEqual(outcomes[0].tool_calls()[0]["step"], "gate")
        self.assertEqual(outcomes[0].usage(), {"input_tokens": 30, "output_tokens": 3})
        self.assertEqual(outcomes[0].details()["steps"]["score"]["status"], RAN)

    def test_a_skipped_branch_is_not_applicable_with_the_gates_reasoning(self) -> None:
        outcomes, calls = self.run_with({"gate": {"applicable": False, "reasoning": "No job named"}})
        self.assertEqual(calls, [("gate", "claude-a")])
        outcome = outcomes[0]
        self.assertEqual((outcome.applicable, outcome.passed, outcome.reasoning), (False, None, "No job named"))
        self.assertEqual({step: run.status for step, run in outcome.steps.items()},
                         {"gate": RAN, "extract": SKIPPED, "tied": SKIPPED, "score": SKIPPED})

    def test_a_failed_step_stops_the_slot_and_is_its_error(self) -> None:
        outcomes, _calls = self.run_with({"gate": {"applicable": True}, "extract": {"advice": [{"id": 1}]},
                                          "tied": StepError("step 'tied': 503 busy")})
        self.assertEqual(outcomes[0].error, "step 'tied': 503 busy")
        self.assertEqual(outcomes[0].steps["tied"].status, ERROR)
        self.assertNotIn("score", outcomes[0].steps)

    def test_a_verdict_without_a_boolean_passed_is_an_error(self) -> None:
        outcomes, _ = self.run_with({"gate": {"applicable": True}, "extract": {"advice": [{"id": 1}]}, "tied": self.TIED}, slots=(SLOT_A,))
        spec = stored_spec(**{"verdict.passed": "steps.score.output.rule"})
        from careerbench_runner.evals.dag.executor import verdict
        context = {"transcript": "T", "steps": {s: {"output": r.output, "tool_results": {}} for s, r in outcomes[0].steps.items()}}
        self.assertIn("not true or false", verdict(parse_spec(spec), context, outcomes[0].steps).error)


class DagEvalFixture:
    def setUp(self) -> None:
        super().setUp()
        target = Target.objects.create(name="t", interface="echo", url="https://x.test")
        self.job = SyntheticJob.objects.create(name="j", target=target, status=JobStatus.COMPLETED)
        persona = Persona.objects.create(user_persona="p", slug="p")
        self.tx = Transcript.objects.create(parent_job=self.job, persona=persona, status=TranscriptStatus.COMPLETED)
        self.dag_eval = EvalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="stepped", name="Stepped", content_hash="tree1", dag=stored_spec(),
            judge_config={"type": "majority_vote", "model": "anthropic/claude-a", "effort": "medium", "votes": 2},
        )

    def make_run(self, **fields) -> EvalRun:
        from careerbench_runner.evals.judges import slots_from_judge_config
        return EvalRun.objects.create(
            name="r", synthetic_job=self.job, applicability_model="anthropic/claude-sonnet-4-6",
            eval_judges={str(self.dag_eval.content_id): slots_from_judge_config(self.dag_eval.judge_config)}, **fields,
        )


@override_settings(JUDGE_TOOL_SERVERS={"ref": {"url": "https://mcp.test/"}}, FASTINO_API_KEY="k")
class PairExecutionTests(DagEvalFixture, TestCase):
    def execute(self, outcomes_or_error):
        run = self.make_run()
        EvalRunBuilder().create_stubs(run, [str(self.tx.uuid)], [str(self.dag_eval.content_id)])
        stub = EvalResult.objects.select_related("transcript", "eval_definition", "eval_run").get(eval_run=run)
        mock = AsyncMock(side_effect=outcomes_or_error) if isinstance(outcomes_or_error, Exception) else AsyncMock(return_value=outcomes_or_error)
        with patch("careerbench_runner.evals.dag.executor.run_pair", mock):
            EvalPairExecutor().execute(stub)
        return mock, list(EvalResult.objects.filter(eval_run=run).order_by("vote_index"))

    def outcome(self, **fields):
        from careerbench_runner.evals.dag.executor import DagOutcome, StepRun
        steps = {"gate": StepRun(type="llm", status=RAN, output={"applicable": True},
                                 tool_calls=[{"server": "ref", "tool": "lookup", "input": {}, "result": "r", "is_error": False}],
                                 usage={"input_tokens": 50, "output_tokens": 5})}
        return DagOutcome(**{"applicable": True, "passed": True, "reasoning": "2/3 tied", "steps": steps, **fields})

    def test_one_row_per_slot_with_the_steps_and_tokens(self) -> None:
        mock, rows = self.execute([self.outcome(), self.outcome(passed=False, reasoning="1/3 tied")])
        spec, transcript, slots, version = mock.await_args.args
        self.assertEqual([s.model for s in slots], ["claude-a", "claude-a"])
        self.assertEqual(version, "tree1")
        self.assertEqual([(r.vote_index, r.passed, r.reasoning) for r in rows], [(0, True, "2/3 tied"), (1, False, "1/3 tied")])
        self.assertEqual(rows[0].details["steps"]["gate"]["output"], {"applicable": True})
        self.assertEqual(rows[0].tool_calls[0]["step"], "gate")
        self.assertEqual((rows[0].judge_prompt_tokens, rows[0].judge_completion_tokens), (50, 5))

    def test_cache_reads_and_writes_are_recorded_and_priced_apart(self) -> None:
        from careerbench_runner.evals.token_updates import cost_for_usage
        from careerbench_runner.llm.usage import LLMUsage

        usage = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100, "cache_write_5m_tokens": 20}
        outcome = self.outcome()
        outcome.steps["gate"].usage = usage
        outcome.steps["gate"].model = "anthropic/claude-opus-4-6"
        _mock, rows = self.execute([outcome, self.outcome()])
        row = rows[0]
        self.assertEqual((row.judge_prompt_tokens, row.judge_cached_tokens, row.judge_completion_tokens), (30, 100, 5))
        self.assertEqual(row.cache_write_tokens, {"judge": {"5m": 20, "1h": 0}})
        expected = cost_for_usage(
            LLMUsage(input_tokens=10, output_tokens=5, cache_read_input_tokens=100, cache_write_5m_tokens=20), "claude-opus-4-6"
        )
        self.assertGreater(expected, 0)
        self.assertAlmostEqual(row.total_cost, expected)

    def test_a_shared_step_is_charged_on_the_first_row_only(self) -> None:
        shared = self.outcome()
        other = self.outcome(passed=False)
        other.steps = shared.steps  # the same StepRun objects, as run_pair hands every slot the shared steps
        _mock, rows = self.execute([shared, other])
        self.assertEqual([(r.judge_prompt_tokens, r.judge_completion_tokens) for r in rows], [(50, 5), (0, 0)])
        self.assertEqual(rows[1].details["steps"]["gate"]["usage"], {"input_tokens": 50, "output_tokens": 5})

    def test_not_applicable_and_errors(self) -> None:
        _mock, rows = self.execute([self.outcome(applicable=False, passed=None, reasoning="No job named"),
                                    self.outcome(passed=None, error="step 'tied': 503")])
        self.assertEqual((rows[0].applicable, rows[0].passed, rows[0].error), (False, None, False))
        self.assertEqual((rows[1].error, rows[1].reasoning), (True, "DAG step failed: step 'tied': 503"))

    def test_an_unexpected_failure_is_an_error_on_every_row(self) -> None:
        _mock, rows = self.execute(RuntimeError("boom"))
        self.assertEqual([(r.error, r.reasoning) for r in rows], [(True, "Judge call or parse failed: boom")] * 2)


class GuardTests(DagEvalFixture, TestCase):
    @override_settings(JUDGE_TOOL_SERVERS={"ref": {"url": "https://mcp.test/", "authorization_token": "t"}}, FASTINO_API_KEY="k")
    def test_runnable(self) -> None:
        self.assertIsNone(tool_servers.run_problem(self.dag_eval, [{"provider": "anthropic"}]))
        self.assertEqual(tool_servers.endpoints([self.dag_eval]), {"ref": "https://mcp.test/"})

    @override_settings(JUDGE_TOOL_SERVERS={"ref": {"url": "https://mcp.test/", "auth": "none"}}, FASTINO_API_KEY="k")
    def test_auth_none_is_runnable(self) -> None:
        self.assertIsNone(tool_servers.run_problem(self.dag_eval, [{"provider": "anthropic"}]))

    @override_settings(JUDGE_TOOL_SERVERS={"ref": {"url": "https://mcp.test/"}}, FASTINO_API_KEY="k")
    def test_a_url_without_credentials_needs_an_api_key(self) -> None:
        problem = tool_servers.run_problem(self.dag_eval, [{"provider": "anthropic"}])
        self.assertIn("has no API key", problem)
        self.assertIn("Explorer → Settings", problem)
        self.assertIn("no API key", tool_servers.find_unrunnable_evals([self.dag_eval])[0])

    @override_settings(JUDGE_TOOL_SERVERS={})
    def test_an_unbound_server_in_a_step(self) -> None:
        with override_settings(FASTINO_API_KEY="k"):
            problem = tool_servers.run_problem(self.dag_eval, [{"provider": "anthropic"}])
            self.assertIn("ref", problem)
            self.assertIn("not configured", problem)
            self.assertIn("Explorer → Settings", problem)

    @override_settings(JUDGE_TOOL_SERVERS={"ref": {"url": "https://mcp.test/", "authorization_token": "t"}}, FASTINO_API_KEY="k")
    def test_an_unbound_server_in_a_tool_step(self) -> None:
        dag = stored_spec(**{"steps.lookups": {**LOOKUPS, "server": "pathways"}})
        EvalDefinition.objects.filter(pk=self.dag_eval.pk).update(dag=dag)
        self.dag_eval.refresh_from_db()
        self.assertEqual(tool_servers.eval_server_names(self.dag_eval), ["ref", "pathways"])
        self.assertIn("pathways", tool_servers.run_problem(self.dag_eval, [{"provider": "anthropic"}]))
        self.assertIn("pathways", tool_servers.find_unrunnable_evals([self.dag_eval])[0])

    @override_settings(JUDGE_TOOL_SERVERS={"ref": {"url": "https://mcp.test/", "authorization_token": "t"}}, FASTINO_API_KEY="")
    def test_a_decision_step_needs_the_key(self) -> None:
        self.assertIn("FASTINO_API_KEY", tool_servers.run_problem(self.dag_eval, [{"provider": "anthropic"}]))
        self.assertIn("FASTINO_API_KEY", tool_servers.find_unrunnable_evals([self.dag_eval])[0])

    @override_settings(JUDGE_TOOL_SERVERS={"ref": {"url": "https://mcp.test/", "authorization_token": "t"}}, DAG_DECISION_PROVIDER="nope", DECISION_MODEL="nope/m1")
    def test_a_decision_step_on_an_unknown_provider(self) -> None:
        self.assertIn("Unknown decision provider: 'nope'", tool_servers.run_problem(self.dag_eval, [{"provider": "anthropic"}]))

    @override_settings(JUDGE_TOOL_SERVERS={"ref": {"url": "https://mcp.test/", "authorization_token": "t"}}, FASTINO_API_KEY="k", DAG_PYTHON_STEPS_ENABLED=False)
    def test_python_steps_switched_off(self) -> None:
        self.assertIn("DAG_PYTHON_STEPS_ENABLED", tool_servers.run_problem(self.dag_eval, [{"provider": "anthropic"}]))

    @override_settings(JUDGE_TOOL_SERVERS={"ref": {"url": "https://mcp.test/", "authorization_token": "t"}}, FASTINO_API_KEY="k")
    def test_slot_llm_steps_need_anthropic_judges(self) -> None:
        problem = tool_servers.run_problem(self.dag_eval, [{"provider": "anthropic"}, {"provider": "openai"}])
        self.assertIn("every judge must be anthropic", problem)

    @override_settings(FASTINO_API_KEY="k")
    def test_a_broken_spec(self) -> None:
        EvalDefinition.objects.filter(pk=self.dag_eval.pk).update(dag=stored_spec(**{"steps.gate.needs": ["score"]}))
        self.dag_eval.refresh_from_db()
        self.assertIn("cycle", tool_servers.dag_problem(self.dag_eval))


@override_settings(JUDGE_TOOL_SERVERS={"ref": {"url": "https://mcp.test/"}}, FASTINO_API_KEY="k")
class BatchRoutingTests(DagEvalFixture, TestCase):
    def test_a_dag_pair_runs_whole_outside_the_batch(self) -> None:
        from careerbench_runner.evals.batching import JudgeBatchService

        run = self.make_run(judge_mode=JudgeMode.BATCH)
        EvalRunBuilder().create_stubs(run, [str(self.tx.uuid)], [str(self.dag_eval.content_id)])
        with patch("careerbench_runner.evals.batching.batch_client_for", return_value=MagicMock()), \
                patch("careerbench_runner.evals.tasks.run_eval_pair.delay") as pair, \
                patch.object(JudgeBatchService, "start_judge_stage") as judge_stage:
            JudgeBatchService().start(run)
        stub = EvalResult.objects.get(eval_run=run)
        pair.assert_called_once_with(str(stub.uuid))
        judge_stage.assert_not_called()


@override_settings(JUDGE_TOOL_SERVERS={"ref": {"url": "https://mcp.test/"}}, FASTINO_API_KEY="k")
class CommandTests(DagEvalFixture, TestCase):
    def test_run_eval_dag_prints_each_step_and_the_verdict(self) -> None:
        calls: list = []
        fake = FakeStep({"gate": {"applicable": True}, "extract": {"advice": [{"id": 1}]},
                         "tied": ExecutorTests.TIED}, calls)
        types = dict(dag_steps.registry._types)
        out = io.StringIO()
        try:
            dag_steps.registry._types.update(llm=fake, decision=fake)
            call_command("run_eval_dag", "stepped", "--transcript", str(self.tx.uuid), stdout=out)
        finally:
            dag_steps.registry._types.clear()
            dag_steps.registry._types.update(types)
        text = out.getvalue()
        for expected in ("── gate · llm · ran", "── score · python · ran", "verdict: PASS · 1/1 tied"):
            self.assertIn(expected, text)
        self.assertEqual(EvalResult.objects.count(), 0)
