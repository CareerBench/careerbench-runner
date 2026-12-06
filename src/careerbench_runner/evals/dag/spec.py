"""The DAG spec: eval.yml with every file its steps name inlined, and the checks that make it runnable.

``read_spec`` turns an eval folder into the JSON stored on ``EvalDefinition.dag``; ``parse_spec``
checks a stored spec (step graph, references, per-type fields) and returns it in topological
order. The content repo's validator runs the same rules, with clearer messages, before merge.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from django.conf import settings

from careerbench_runner.content.canary import strip_canary

STEP_TYPES = ("llm", "decision", "python", "tool")
STEP_ID = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
REF = re.compile(r"^(transcript|steps\.([a-z0-9_]+)\.(output|tool_results)(?:\.([A-Za-z0-9_.]+))?)$")
TEMPLATE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\}\}")
LOOP_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
RESERVED_LOOP_NAMES = ("transcript", "steps", "input")
METADATA_KEYS = ("id", "name", "description", "status", "judge_config", "validation_stats", "research_grounding")
STORED_KEYS = ("type", "needs", "when", "input", "model", "effort", "tools", "server", "tool", "arguments", "for_each")


class SpecError(ValueError):
    """eval.yml can't be run as declared."""


@dataclass(frozen=True)
class Step:
    id: str
    type: str
    needs: tuple[str, ...]
    when: dict[str, Any] | None
    input: dict[str, str]
    model: str | None
    effort: str | None
    tools: list[dict[str, Any]] | None
    prompt: str | None
    decision: dict[str, Any] | None
    function: dict[str, str] | None
    output_schema: dict[str, Any]
    server: str | None = None
    tool: str | None = None
    arguments: dict[str, Any] = field(default_factory=dict)
    for_each: dict[str, str] | None = None

    @property
    def pinned(self) -> bool:
        return self.model is not None

    def server_entries(self) -> list[dict[str, Any]]:
        """The servers this step calls, as ``[{server, allow}]``: an llm step's tools, or a tool step's one tool."""
        if self.type == "tool":
            return [{"server": self.server, "allow": [self.tool]}]
        return list(self.tools or [])


@dataclass(frozen=True)
class Spec:
    steps: dict[str, Step]  # topological order
    verdict: dict[str, Any]
    ancestors: dict[str, frozenset[str]] = field(default_factory=dict)
    per_slot: frozenset[str] = frozenset()

    def tools(self) -> list[dict[str, Any]]:
        return [entry for step in self.steps.values() for entry in step.server_entries()]


def read_spec(folder: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(metadata, stored_spec)`` from ``folder/eval.yml``; prompts, decisions, functions and schemas are inlined."""
    raw = yaml.safe_load((folder / "eval.yml").read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SpecError("eval.yml must be a mapping")
    metadata = {key: raw.get(key) for key in METADATA_KEYS}
    steps: dict[str, Any] = {}
    for step_id, step in (raw.get("steps") or {}).items():
        stored = {key: step[key] for key in STORED_KEYS if key in step}
        if "prompt" in step:
            stored["prompt"] = strip_canary(_read(folder, step["prompt"]))
        if "decision" in step:
            stored["decision"] = json.loads(_read(folder, step["decision"]))
        if "function" in step:
            relative, name = str(step["function"]).rsplit(":", 1)
            stored["function"] = {"file": relative, "name": name, "source": _read(folder, relative)}
        if "output" in step:
            stored["output_schema"] = json.loads(_read(folder, step["output"]))
        steps[step_id] = stored
    # Postgres jsonb doesn't keep object key order, so the declaration order is stored as a list.
    spec = {"order": list(steps), "steps": steps, "verdict": raw.get("verdict") or {}}
    parse_spec(spec)
    return metadata, spec


def ordered_steps(data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """The stored spec's steps in declaration order (``order``), any others after them."""
    steps = data.get("steps") or {}
    order = [step_id for step_id in data.get("order") or [] if step_id in steps]
    return [(step_id, steps[step_id]) for step_id in order + [s for s in steps if s not in order]]


def _read(folder: Path, relative: str) -> str:
    path = (folder / relative).resolve()
    if folder.resolve() not in path.parents:
        raise SpecError(f"{relative} is outside the eval folder")
    if not path.is_file():
        raise SpecError(f"{relative} does not exist")
    return path.read_text(encoding="utf-8")


def ref_target(ref: str) -> tuple[str, str, str] | None:
    """``(step, kind, rest)`` for a steps.* reference, ``None`` for the transcript; raises on a malformed one."""
    match = REF.match(ref) if isinstance(ref, str) else None
    if match is None:
        raise SpecError(f"{ref!r} is not a reference (transcript, steps.<id>.output[.path], steps.<id>.tool_results.<tool>)")
    if match.group(1) == "transcript":
        return None
    return match.group(2), match.group(3), match.group(4) or ""


def condition_refs(condition: Any) -> list[str]:
    if not isinstance(condition, dict):
        return []
    refs = [condition["ref"]] if "ref" in condition else []
    for key in ("all", "any"):
        for inner in condition.get(key) or []:
            refs += condition_refs(inner)
    return refs


def parse_spec(data: dict[str, Any]) -> Spec:
    """Check a stored spec and return it ordered; raises ``SpecError`` listing every problem."""
    problems: list[str] = []
    raw_steps = data.get("steps") or {}
    if not raw_steps:
        raise SpecError("eval.yml declares no steps")
    if len(raw_steps) > settings.DAG_MAX_STEPS:
        problems.append(f"{len(raw_steps)} steps; DAG_MAX_STEPS is {settings.DAG_MAX_STEPS}")

    steps: dict[str, Step] = {}
    for step_id, raw in ordered_steps(data):
        kind = raw.get("type")
        if not STEP_ID.match(str(step_id)):
            problems.append(f"step id {step_id!r} must be snake_case")
        if kind not in STEP_TYPES:
            problems.append(f"step {step_id!r}: type must be one of {', '.join(STEP_TYPES)}")
            continue
        required = {"llm": ["prompt"], "decision": ["decision"], "python": ["function"], "tool": ["server", "tool"]}[kind]
        for name in required:
            if not raw.get(name):
                problems.append(f"step {step_id!r}: a {kind} step needs {name}")
        if not isinstance(raw.get("output_schema"), dict):
            problems.append(f"step {step_id!r}: needs an output schema")
        if kind != "llm" and (raw.get("tools") or raw.get("effort")):
            problems.append(f"step {step_id!r}: only llm steps take tools and effort")
        if kind in ("python", "tool") and raw.get("model"):
            problems.append(f"step {step_id!r}: a {kind} step has no model")
        if kind == "tool":
            problems += tool_step_problems(step_id, raw)
        elif raw.get("server") or raw.get("tool") or raw.get("arguments") or raw.get("for_each"):
            problems.append(f"step {step_id!r}: only tool steps take server, tool, arguments and for_each")
        steps[step_id] = Step(
            id=step_id, type=kind, needs=tuple(raw.get("needs") or ()), when=raw.get("when"),
            input=dict(raw.get("input") or {}), model=raw.get("model"), effort=raw.get("effort"),
            tools=raw.get("tools"), prompt=raw.get("prompt"), decision=raw.get("decision"),
            function=raw.get("function"), output_schema=raw.get("output_schema") or {},
            server=raw.get("server"), tool=raw.get("tool"), arguments=dict(raw.get("arguments") or {}),
            for_each=raw.get("for_each"),
        )

    order, ancestors = _order(steps, problems)
    for step in steps.values():
        refs = list(step.input.values()) + condition_refs(step.when) + tool_step_refs(step)
        for ref in refs:
            _check_ref(ref, step, steps, ancestors.get(step.id, frozenset()), problems)
    verdict = data.get("verdict") or {}
    if "passed" not in verdict or "reasoning" not in verdict:
        problems.append("verdict needs passed and reasoning")
    reasoning = verdict.get("reasoning")
    for ref in [verdict.get("applicable"), verdict.get("passed")] + (reasoning if isinstance(reasoning, list) else [reasoning]):
        if ref is not None:
            _check_ref(ref, None, steps, None, problems)
    if problems:
        raise SpecError("; ".join(problems))

    ordered = {step_id: steps[step_id] for step_id in order}
    # An llm step without a pinned model runs on each judge slot's model; so does every step after one.
    per_slot: set[str] = set()
    for step_id in order:
        step = steps[step_id]
        if (step.type == "llm" and not step.pinned) or any(need in per_slot for need in step.needs):
            per_slot.add(step_id)
    return Spec(steps=ordered, verdict=verdict, ancestors=ancestors, per_slot=frozenset(per_slot))


def _order(steps: dict[str, Step], problems: list[str]) -> tuple[list[str], dict[str, frozenset[str]]]:
    for step in steps.values():
        for need in step.needs:
            if need not in steps:
                problems.append(f"step {step.id!r} needs {need!r}, which is not a step")
    order: list[str] = []
    ancestors: dict[str, frozenset[str]] = {}
    state: dict[str, str] = {}

    def visit(step_id: str, path: tuple[str, ...]) -> None:
        if state.get(step_id) == "done":
            return
        if state.get(step_id) == "visiting":
            problems.append(f"the steps' needs form a cycle: {' -> '.join(path + (step_id,))}")
            return
        state[step_id] = "visiting"
        found: set[str] = set()
        for need in steps[step_id].needs:
            if need in steps:
                visit(need, path + (step_id,))
                found |= {need} | ancestors.get(need, frozenset())
        state[step_id] = "done"
        ancestors[step_id] = frozenset(found)
        order.append(step_id)

    for step_id in steps:
        visit(step_id, ())
    return order, ancestors


def _check_ref(ref: Any, step: Step | None, steps: dict[str, Step], allowed: frozenset[str] | None, problems: list[str]) -> None:
    where = f"step {step.id!r}" if step else "verdict"
    try:
        target = ref_target(ref)
    except SpecError as exc:
        problems.append(f"{where}: {exc}")
        return
    if target is None:
        return
    target_id, kind, rest = target
    if target_id not in steps:
        problems.append(f"{where} references {ref!r}: there is no step {target_id!r}")
        return
    if allowed is not None and target_id not in allowed:
        problems.append(f"{where} references {ref!r}, but {target_id!r} is not among its needs")
    if kind == "tool_results":
        tool = rest.split(".")[0]
        target_step = steps[target_id]
        allowed_tools = set()
        if target_step.type in ("llm", "tool"):
            for entry in target_step.server_entries():
                allowed_tools.update(entry.get("allow") or [])
        if tool not in allowed_tools:
            problems.append(f"{where} references {ref!r}, but step {target_id!r} may not call {tool!r}")


def is_reference(value: Any) -> bool:
    """Whether a tool step's argument is a reference to resolve, rather than a template or a literal."""
    if not isinstance(value, str):
        return False
    return value == "transcript" or value.startswith("steps.")


def tool_step_refs(step: Step) -> list[str]:
    """The references a tool step reads: its ``for_each`` list and every argument that is a reference."""
    if step.type != "tool":
        return []
    refs = []
    if isinstance(step.for_each, dict) and isinstance(step.for_each.get("in"), str):
        refs.append(step.for_each["in"])
    for value in step.arguments.values():
        if is_reference(value):
            refs.append(value)
    return refs


def tool_step_problems(step_id: str, raw: dict[str, Any]) -> list[str]:
    """A tool step's own fields: no prompt, decision or function; ``for_each`` and templates line up."""
    problems = []
    for name in ("prompt", "decision", "function", "input"):
        if raw.get(name):
            problems.append(f"step {step_id!r}: a tool step takes arguments, not {name}")
    arguments = raw.get("arguments") or {}
    if not isinstance(arguments, dict):
        return problems + [f"step {step_id!r}: arguments must be a mapping"]

    loop_name = None
    for_each = raw.get("for_each")
    if for_each is not None:
        loop_name = for_each.get("as") if isinstance(for_each, dict) else None
        if not isinstance(for_each, dict) or not is_reference(for_each.get("in")):
            problems.append(f"step {step_id!r}: for_each needs 'in', a reference to a list")
        if not isinstance(loop_name, str) or not LOOP_NAME.match(loop_name) or loop_name in RESERVED_LOOP_NAMES:
            problems.append(f"step {step_id!r}: for_each needs 'as', a name for each item (not transcript, steps or input)")
            loop_name = None

    for name, value in arguments.items():
        if not isinstance(value, str) or is_reference(value):
            continue
        for placeholder in TEMPLATE.findall(value):
            head = placeholder.split(".")[0]
            if loop_name is None:
                problems.append(f"step {step_id!r}: argument {name!r} uses {{{{{placeholder}}}}}, but templates need for_each")
            elif head != loop_name:
                problems.append(f"step {step_id!r}: argument {name!r} uses {{{{{placeholder}}}}}; templates read the for_each item {loop_name!r}")
    return problems
