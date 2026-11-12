"""Step types and their registry.

A step type turns ``(step, inputs, run context)`` into a ``StepResult``. The three built in:

- ``llm``: the prompt, filled with the transcript and the step's inputs, answered as JSON in
  the step's output schema by an Anthropic model, which may call the step's MCP tools
  through the connector. Tool results are kept whole for later steps.
- ``decision``: typed questions to a decision model (``fastino/*``), expanded from the
  step's decision file; the output is every answer with its confidence.
- ``python``: the eval's own function, compiled once per eval version and called in a
  worker thread with a timeout. It runs in-process: trusted content.
"""
from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass, field
from typing import Any, ClassVar

from asgiref.sync import sync_to_async
from django.conf import settings
from jsonschema import Draft202012Validator

from careerbench_runner.evals.dag.refs import TEMPLATE, as_text, render, walk
from careerbench_runner.evals.dag.spec import Step
from careerbench_runner.llm.anthropic_client import TOOL_RESULT_MAX_CHARS

MAX_CHOICES = 255
DECISION_VENDOR = "fastino"


class StepError(Exception):
    """A step failed; carries what it had done (tool calls, output) for the row."""

    def __init__(self, message: str, *, tool_calls: list[dict] | None = None, output: Any = None) -> None:
        super().__init__(message)
        self.tool_calls = tool_calls or []
        self.output = output


@dataclass
class StepResult:
    output: Any
    model: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_results: dict[str, list[Any]] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=dict)
    trace: dict[str, Any] = field(default_factory=dict)  # what the step sent, kept for reviewers (a decision step's questions)


@dataclass(frozen=True)
class Slot:
    """A judge slot: the model an unpinned llm step runs on."""

    provider: str
    model: str
    effort: str | None = None


class StepType:
    key: ClassVar[str]

    async def run(self, step: Step, inputs: dict[str, Any], transcript: str, slot: Slot, eval_version: str) -> StepResult:
        raise NotImplementedError


class StepRegistry:
    def __init__(self) -> None:
        self._types: dict[str, StepType] = {}

    def register(self, step_type: type[StepType]) -> type[StepType]:
        key = step_type.key
        if key in self._types and type(self._types[key]) is not step_type:
            raise ValueError(f"step type {key!r} is already registered")
        self._types[key] = step_type()
        return step_type

    def get(self, key: str) -> StepType:
        try:
            return self._types[key]
        except KeyError:
            raise ValueError(f"unknown step type {key!r}") from None

    def keys(self) -> list[str]:
        return list(self._types)


registry = StepRegistry()


def check_output(step: Step, output: Any, **context: Any) -> None:
    error = next(iter(sorted(Draft202012Validator(step.output_schema).iter_errors(output), key=lambda e: list(e.path))), None)
    if error is not None:
        where = ".".join(str(part) for part in error.path) or "(root)"
        raise StepError(f"step {step.id!r}: output doesn't match its schema at {where}: {error.message}", output=output, **context)


def split_model(model: str) -> tuple[str, str]:
    vendor, _, name = model.partition("/")
    if not name:
        raise StepError(f"model {model!r} must be vendor/model")
    return vendor, name


def parse_result(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


@registry.register
class LlmStep(StepType):
    key = "llm"

    async def run(self, step: Step, inputs: dict[str, Any], transcript: str, slot: Slot, eval_version: str) -> StepResult:
        from careerbench_runner.evals import tool_servers
        from careerbench_runner.llm.factory import create_llm_client

        if step.model:
            provider, model = split_model(step.model)
            effort = step.effort
        else:
            provider, model, effort = slot.provider, slot.model, step.effort or slot.effort
        if provider != tool_servers.TOOL_PROVIDER:
            raise StepError(f"step {step.id!r}: llm steps run on {tool_servers.TOOL_PROVIDER} models, not {provider}")
        prompt = render_prompt(step.prompt or "", transcript, inputs)
        servers = await sync_to_async(tool_servers.bind)(step.tools) if step.tools else []
        usage: dict[str, int] = {}
        client = create_llm_client(provider, thinking_effort=effort)
        try:
            output, calls = await client.generate_json_with_tools(
                prompt, model, step.output_schema, servers, max_tokens=4000, result_max_chars=None, usage=usage
            )
        except Exception as exc:
            raise StepError(f"step {step.id!r}: {exc}", tool_calls=stored_calls(getattr(exc, "tool_calls", []))) from exc
        finally:
            await client.aclose()
        stored = stored_calls(calls)
        check_output(step, output, tool_calls=stored)
        results: dict[str, list[Any]] = {}
        for call in calls:
            if not call["is_error"]:
                results.setdefault(call["tool"], []).append(parse_result(call["result"]))
        return StepResult(output=output, model=f"{provider}/{model}", tool_calls=stored, tool_results=results, usage=usage)


def render_prompt(prompt: str, transcript: str, inputs: dict[str, Any]) -> str:
    return render(prompt.replace("{{transcript}}", transcript), {"input": inputs})


def stored_calls(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Calls as stored on the row: results cut to the same length the classic judge keeps."""
    return [{**call, "result": (call.get("result") or "")[:TOOL_RESULT_MAX_CHARS]} for call in calls]


@registry.register
class DecisionStep(StepType):
    key = "decision"

    async def run(self, step: Step, inputs: dict[str, Any], transcript: str, slot: Slot, eval_version: str) -> StepResult:
        from careerbench_runner.llm.fastino_client import DecisionModelError, FastinoClient, normalize_answer

        model = step.model or settings.DECISION_MODEL
        vendor, _name = split_model(model)
        if vendor != DECISION_VENDOR:
            raise StepError(f"step {step.id!r}: decision steps run on {DECISION_VENDOR}/* models, not {model}")
        decision = step.decision or {}
        questions = build_questions(decision, inputs)
        state = decision_state(decision, inputs, transcript)
        try:
            client = FastinoClient()
        except DecisionModelError as exc:
            raise StepError(f"step {step.id!r}: {exc}") from exc
        try:
            response = await client.ask(model, state, questions)
        except DecisionModelError as exc:
            raise StepError(f"step {step.id!r}: {exc}") from exc
        finally:
            await client.aclose()
        answers = {qid: normalize_answer(answer) for qid, answer in (response.get("answers") or {}).items()}
        missing = sorted(set(questions) - set(answers))
        if missing:
            raise StepError(f"step {step.id!r}: no answer for {', '.join(missing)}", output=response)
        threshold = decision.get("confidence_threshold")
        confidences = [a["confidence"] for a in answers.values()]
        output = {
            "answers": answers,
            "uncertain": [qid for qid, a in answers.items() if threshold is not None and a["confidence"] < threshold],
            "min_confidence": min(confidences) if confidences else None,
        }
        check_output(step, output)
        usage = {"input_tokens": int(((response.get("usage") or {}).get("input_tokens")) or 0), "output_tokens": 0}
        return StepResult(output=output, model=model, usage=usage, trace={"questions": questions})


def decision_state(decision: dict[str, Any], inputs: dict[str, Any], transcript: str) -> Any:
    ref = (decision.get("state") or {}).get("ref", "transcript")
    if ref == "transcript":
        return transcript
    value = walk({"input": inputs}, ref)
    return value if isinstance(value, (str, dict)) else as_text(value)


def build_questions(decision: dict[str, Any], inputs: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The decision file's questions with ``for_each`` expanded and ``criteria.from`` filled in."""
    questions: dict[str, dict[str, Any]] = {}
    for qid, question in (decision.get("questions") or {}).items():
        if qid == "for_each":
            items = walk({"input": inputs}, question["in"]) or []
            for item in items:
                values = {"input": inputs, question["as"]: item}
                item_id = render(question["id"], values)
                if item_id in questions:
                    raise StepError(f"two questions would have the id {item_id!r}")
                questions[item_id] = expand_question(question["question"], values)
        else:
            questions[qid] = expand_question(question, {"input": inputs})
    if not questions:
        raise StepError("the decision step has no questions to ask")
    return questions


def expand_question(question: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    expanded = {"type": question["type"], "instructions": render(question["instructions"], values)}
    criteria = question.get("criteria")
    if isinstance(criteria, dict) and "from" in criteria:
        options: dict[str, str] = {}
        for entry in walk(values, criteria["from"]) or []:
            local = {**values, criteria["as"]: entry}
            options.setdefault(render(criteria["key"], local), render(criteria["label"], local))
        criteria = options
    elif isinstance(criteria, dict):
        criteria = {key: render(label, values) for key, label in criteria.items()}
    elif isinstance(criteria, list):
        criteria = [render(label, values) for label in criteria]
    if question.get("extra_criteria"):
        criteria = {**(criteria or {}), **{key: render(label, values) for key, label in question["extra_criteria"].items()}}
    if criteria is not None:
        if isinstance(criteria, dict) and not criteria:
            raise StepError("a choice question has no options")
        if len(criteria) > MAX_CHOICES:
            raise StepError(f"a question has {len(criteria)} options; the most is {MAX_CHOICES}")
        expanded["criteria"] = criteria
    leftover = [m for m in TEMPLATE.findall(json.dumps(expanded))]
    if leftover:
        raise StepError(f"unfilled placeholders: {', '.join(sorted(set(leftover)))}")
    return expanded


_compiled: dict[tuple[str, str], Any] = {}
_compiled_lock = threading.Lock()


def step_function(step: Step, eval_version: str):
    """The python step's function, compiled once per eval version and step."""
    key = (eval_version, step.id)
    with _compiled_lock:
        if key not in _compiled:
            function = step.function or {}
            namespace: dict[str, Any] = {"__name__": f"eval_step_{step.id}"}
            exec(compile(function["source"], function["file"], "exec"), namespace)  # noqa: S102 - trusted content
            _compiled[key] = namespace[function["name"]]
        return _compiled[key]


@registry.register
class PythonStep(StepType):
    key = "python"

    async def run(self, step: Step, inputs: dict[str, Any], transcript: str, slot: Slot, eval_version: str) -> StepResult:
        if not settings.DAG_PYTHON_STEPS_ENABLED:
            raise StepError(f"step {step.id!r}: python steps are off (DAG_PYTHON_STEPS_ENABLED)")
        try:
            function = step_function(step, eval_version)
        except Exception as exc:
            raise StepError(f"step {step.id!r}: {step.function['file']} failed to load: {exc!r}") from exc
        try:
            output = await asyncio.wait_for(asyncio.to_thread(function, inputs), settings.DAG_PYTHON_TIMEOUT_S)
        except TimeoutError as exc:
            raise StepError(f"step {step.id!r}: still running after {settings.DAG_PYTHON_TIMEOUT_S}s") from exc
        except Exception as exc:
            raise StepError(f"step {step.id!r}: raised {exc!r}") from exc
        if not isinstance(output, dict):
            raise StepError(f"step {step.id!r}: returned {type(output).__name__}, not a dict", output=output)
        check_output(step, output)
        return StepResult(output=output, model="python")
