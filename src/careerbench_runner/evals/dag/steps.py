"""Step types and their registry.

A step type turns ``(step, inputs, run context)`` into a ``StepResult``. The three built in:

- ``llm``: the prompt, filled with the transcript and the step's inputs, answered as JSON in
  the step's output schema by an Anthropic model, which may call the step's MCP tools
  through the connector. Tool results are kept whole for later steps.
- ``decision``: typed questions to a decision model (``llm.decision_factory``: the step's
  ``vendor/model``, else ``DAG_DECISION_PROVIDER``), expanded from the step's decision
  file; the output is every answer with its confidence.
- ``python``: the eval's own function, compiled once per eval version and called in a
  worker thread with a timeout. It runs in-process: trusted content.
- ``tool``: one MCP tool called by the Runner itself, with no model: once, or once per item
  of a ``for_each`` list. Its results are recorded like an llm step's tool calls.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, ClassVar

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import caches
from jsonschema import Draft202012Validator
from redis.exceptions import RedisError

from careerbench_runner.evals.dag.refs import TEMPLATE, as_text, render, walk
from careerbench_runner.evals.dag.spec import Step
from careerbench_runner.llm.anthropic_client import TOOL_RESULT_MAX_CHARS

logger = logging.getLogger(__name__)

MAX_CHOICES = 255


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
        usage: dict[str, int] = {}
        client = create_llm_client(provider, thinking_effort=effort)
        try:
            servers = await sync_to_async(tool_servers.bind)(step.tools) if step.tools else []
            output, calls = await client.generate_json_with_tools(
                prompt, model, step.output_schema, servers, max_tokens=4000, result_max_chars=None, usage=usage
            )
        except Exception as exc:
            from careerbench_runner.evals.tool_auth import ToolAuthError
            from careerbench_runner.llm.retry import is_mcp_auth_error, mcp_auth_error_message

            detail = str(exc)
            if isinstance(exc, ToolAuthError):
                server_name = next((str(entry["server"]) for entry in step.tools or []), "unknown")
                detail = tool_servers.auth_failed_message(server_name, detail)
            elif is_mcp_auth_error(exc):
                detail = mcp_auth_error_message(exc)
            raise StepError(f"step {step.id!r}: {detail}", tool_calls=stored_calls(getattr(exc, "tool_calls", []))) from exc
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
        from careerbench_runner.llm.decision_base import DecisionModelError
        from careerbench_runner.llm.decision_factory import create_decision_client, decision_model

        try:
            provider, model = decision_model(step.model)
        except ValueError as exc:
            raise StepError(f"step {step.id!r}: {exc}") from exc
        decision = step.decision or {}
        questions = build_questions(decision, inputs)
        state = decision_state(decision, inputs, transcript)
        try:
            client = create_decision_client(provider)
        except (ValueError, DecisionModelError) as exc:
            raise StepError(f"step {step.id!r}: {exc}") from exc
        try:
            response = await client.decide(model, state, questions)
        except DecisionModelError as exc:
            raise StepError(f"step {step.id!r}: {exc}") from exc
        finally:
            await client.aclose()
        answers = response.get("answers") or {}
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
        usage = {"input_tokens": int((response.get("usage") or {}).get("input_tokens") or 0), "output_tokens": 0}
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


def open_tool_client(server: dict[str, Any]):
    """An MCP client for a bound server (``tool_servers.bind``), sending its token as a bearer header."""
    from mcp import Client
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    headers = {}
    if server.get("authorization_token"):
        headers["Authorization"] = f"Bearer {server['authorization_token']}"
    http_client = create_mcp_http_client(headers=headers)
    transport = streamable_http_client(server["url"], http_client=http_client)
    return Client(transport, read_timeout_seconds=settings.DAG_TOOL_TIMEOUT_S)


def tool_result_texts(result: Any) -> list[str]:
    return [block.text for block in result.content if getattr(block, "type", None) == "text"]


def parse_tool_result(result: Any) -> Any:
    """A tool's answer as later steps read it: the JSON in its text content, as an llm step records it.

    Several text blocks (a server returning a list, one block per item) become a list.
    """
    texts = tool_result_texts(result)
    if len(texts) == 1:
        return parse_result(texts[0])
    if texts:
        return [parse_result(text) for text in texts]
    return result.structured_content


def tool_arguments(inputs: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    from careerbench_runner.evals.dag.refs import fill_template

    arguments = dict(inputs.get("arguments") or {})
    for name, template in (inputs.get("templates") or {}).items():
        arguments[name] = fill_template(template, values)
    return arguments


def planned_tool_calls(step: Step, inputs: dict[str, Any]) -> list[tuple[Any, dict[str, Any]]]:
    """``(item, arguments)`` per call: one call, or one per ``for_each`` item (none for an empty list)."""
    if not step.for_each:
        return [(None, tool_arguments(inputs, {}))]
    items = inputs.get("items")
    if items is None:
        return []
    if not isinstance(items, list):
        raise StepError(f"step {step.id!r}: for_each.in is {type(items).__name__}, not a list")
    loop_name = step.for_each["as"]
    planned = []
    for item in items:
        arguments = tool_arguments(inputs, {loop_name: item})
        planned.append((item, arguments))
    return planned


def tool_retry_attempts() -> int:
    return max(1, int(settings.DAG_TOOL_MAX_ATTEMPTS))


def tool_retry_delay(attempt: int) -> float:
    """Backoff before attempt index ``attempt`` (0-based), after a failed try."""
    initial = float(settings.DAG_TOOL_RETRY_BACKOFF_S)
    capped = float(settings.DAG_TOOL_RETRY_BACKOFF_MAX_S)
    return min(initial * (2 ** attempt), capped)


def tool_step_time_limit(n_calls: int) -> float:
    """Budget for every call of a tool step, including retries, pacing, and backoff between them."""
    attempts = tool_retry_attempts()
    per_call = float(settings.DAG_TOOL_TIMEOUT_S) * attempts
    backoff = sum(tool_retry_delay(i) for i in range(attempts - 1))
    pace_s = max(0.0, float(getattr(settings, "DAG_TOOL_CALL_PACE_S", 0.0) or 0.0))
    pacing = pace_s * max(0, n_calls - 1)
    return (per_call + backoff) * n_calls + pacing


class ToolSession:
    """One MCP session shared by a tool step's calls, opened on first use and reopened after a failure.

    Opening a session costs the server several requests of its own (initialize, the event stream,
    the closing delete), so a session per call multiplies the load on a rate-limited server.
    """

    def __init__(self, server: dict[str, Any]) -> None:
        self.server = server
        self.stack: AsyncExitStack | None = None
        self.client: Any = None

    async def connected(self) -> Any:
        if self.client is not None:
            return self.client
        stack = AsyncExitStack()
        client = await stack.enter_async_context(open_tool_client(self.server))
        self.stack = stack
        self.client = client
        return client

    async def close(self) -> None:
        stack = self.stack
        self.stack = None
        self.client = None
        if stack is None:
            return
        try:
            await stack.aclose()
        # Closing a session whose transport already broke raises whatever broke it (often an
        # ExceptionGroup); the failure that matters was already raised by the call.
        except Exception as exc:
            logger.debug("closing a broken MCP session failed: %r", exc)


async def call_tool_with_retries(step: Step, session: ToolSession, arguments: dict[str, Any]) -> Any:
    """One MCP call on the step's session; retries transport/protocol failures with exponential backoff.

    Soft tool errors (``result.is_error``) are returned as-is and not retried. A failed attempt
    closes the session, so the retry (and every later call) gets a fresh one rather than a
    broken transport.
    """
    attempts = tool_retry_attempts()
    last_exc: BaseException | None = None
    for attempt in range(attempts):
        try:
            client = await session.connected()
            return await client.call_tool(step.tool, arguments)
        except Exception as exc:
            last_exc = exc
            await session.close()
            if attempt + 1 >= attempts:
                break
            delay = tool_retry_delay(attempt)
            logger.warning(
                "tool %s.%s attempt %s/%s failed (%r); retrying in %.1fs",
                step.server,
                step.tool,
                attempt + 1,
                attempts,
                exc,
                delay,
            )
            await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc


class ToolResultCache:
    """Tool results kept in Redis for tools the server's binding lists in ``cache_tools``.

    A hit answers the call without contacting the server. Keys hold the server's URL, the tool and
    the arguments (never the token), so a binding pointed at another endpoint starts empty.
    """

    def __init__(self, step: Step, server: dict[str, Any]) -> None:
        binding = settings.JUDGE_TOOL_SERVERS.get(step.server) or {}
        cache_tools = binding.get("cache_tools") or []
        self.ttl_s = int(settings.DAG_TOOL_CACHE_TTL_S)
        self.enabled = self.ttl_s > 0 and step.tool in cache_tools
        self.url = server["url"]
        self.tool = step.tool

    def key(self, arguments: dict[str, Any]) -> str:
        request = json.dumps({"url": self.url, "tool": self.tool, "arguments": arguments}, sort_keys=True)
        return hashlib.sha256(request.encode()).hexdigest()

    async def get(self, arguments: dict[str, Any]) -> dict[str, Any] | None:
        """``{text, parsed}`` of an earlier call with these arguments, or None."""
        if not self.enabled:
            return None
        try:
            return await caches["tool_results"].aget(self.key(arguments))
        except RedisError as exc:
            logger.warning("tool result cache unavailable, calling %s: %r", self.tool, exc)
            return None

    async def put(self, arguments: dict[str, Any], text: str, parsed: Any) -> None:
        if not self.enabled:
            return
        try:
            await caches["tool_results"].aset(self.key(arguments), {"text": text, "parsed": parsed}, self.ttl_s)
        except RedisError as exc:
            logger.warning("tool result cache unavailable, not keeping %s result: %r", self.tool, exc)


async def make_tool_calls(step: Step, server: dict[str, Any], planned: list[tuple[Any, dict[str, Any]]],
                          calls: list[dict[str, Any]], results: list[Any]) -> None:
    """Every planned call in order over one MCP session, stopping at the first error result.

    Fills ``calls`` and ``results`` as it goes, so a failure part-way keeps the calls already made.
    A call the cache answers is recorded with ``cached: true`` and never reaches the server; the
    session opens only when a call does. A short pause between calls to the server reduces MCP
    -32603 rate-limit failures on large for_each.
    """
    pace_s = max(0.0, float(getattr(settings, "DAG_TOOL_CALL_PACE_S", 0.0) or 0.0))
    cache = ToolResultCache(step, server)
    session = ToolSession(server)
    calls_to_server = 0
    try:
        for _item, arguments in planned:
            hit = await cache.get(arguments)
            if hit is not None:
                calls.append({"server": step.server, "tool": step.tool, "input": arguments, "result": hit["text"],
                              "is_error": False, "cached": True})
                results.append(hit["parsed"])
                continue
            if calls_to_server > 0 and pace_s > 0:
                await asyncio.sleep(pace_s)
            calls_to_server += 1
            result = await call_tool_with_retries(step, session, arguments)
            text = "\n".join(tool_result_texts(result))
            is_error = bool(result.is_error)
            calls.append({"server": step.server, "tool": step.tool, "input": arguments, "result": text, "is_error": is_error})
            if is_error:
                return
            parsed = parse_tool_result(result)
            results.append(parsed)
            await cache.put(arguments, text, parsed)
    finally:
        await session.close()


@registry.register
class ToolStep(StepType):
    """One MCP tool called from the Runner, with no model: once, or once per ``for_each`` item, in order."""

    key = "tool"

    async def run(self, step: Step, inputs: dict[str, Any], transcript: str, slot: Slot, eval_version: str) -> StepResult:
        from careerbench_runner.evals import tool_servers

        model = f"{step.server}/{step.tool}"
        planned = planned_tool_calls(step, inputs)
        if not planned:
            check_output(step, [])
            return StepResult(output=[], model=model)

        calls: list[dict[str, Any]] = []
        results: list[Any] = []
        time_limit = tool_step_time_limit(len(planned))
        try:
            bound = await sync_to_async(tool_servers.bind)(step.server_entries())
            async with asyncio.timeout(time_limit):
                await make_tool_calls(step, bound[0], planned, calls, results)
        except TimeoutError as exc:
            raise StepError(f"step {step.id!r}: {step.server} didn't answer within {time_limit:g}s",
                            tool_calls=stored_calls(calls)) from exc
        except Exception as exc:
            from careerbench_runner.evals.tool_auth import ToolAuthError

            # The MCP client reports transport and protocol failures from its task group, often as an
            # ExceptionGroup, so there is no narrower type to catch; the row records the message.
            detail = repr(exc)
            if isinstance(exc, ToolAuthError) or tool_servers.looks_like_auth_failure(detail):
                raise StepError(
                    f"step {step.id!r}: {tool_servers.auth_failed_message(step.server, detail)}",
                    tool_calls=stored_calls(calls),
                ) from exc
            raise StepError(f"step {step.id!r}: calling {step.server}.{step.tool} failed: {detail}",
                            tool_calls=stored_calls(calls)) from exc

        stored = stored_calls(calls)
        if calls[-1]["is_error"]:
            message = calls[-1]["result"][:500]
            if tool_servers.looks_like_auth_failure(message):
                raise StepError(
                    f"step {step.id!r}: {tool_servers.auth_failed_message(step.server, message)}",
                    tool_calls=stored,
                )
            raise StepError(f"step {step.id!r}: {step.tool} returned an error: {message}", tool_calls=stored)
        if step.for_each:
            output = []
            for (item, _arguments), result in zip(planned, results, strict=True):
                output.append({"item": item, "result": result})
        else:
            output = results[0]
        check_output(step, output, tool_calls=stored)
        return StepResult(output=output, model=model, tool_calls=stored, tool_results={step.tool: results})
