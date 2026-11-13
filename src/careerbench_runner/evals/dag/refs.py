"""References, conditions and templates over a run's context.

The context holds the transcript text and, per step that has run, its ``output`` and the
whole results of its tool calls (``tool_results``: tool name -> list of parsed results, one
per call). A reference to a skipped step, or to a missing key, resolves to ``None``.
"""
from __future__ import annotations

import json
import re
from typing import Any

from careerbench_runner.evals.dag.spec import TEMPLATE, Step, is_reference, ref_target


def walk(value: Any, path: str) -> Any:
    for part in [p for p in path.split(".") if p]:
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return None
    return value


def resolve(ref: str, context: dict[str, Any]) -> Any:
    target = ref_target(ref)
    if target is None:
        return context["transcript"]
    step_id, kind, rest = target
    state = context["steps"].get(step_id)
    if state is None:
        return None
    if kind == "output":
        return walk(state.get("output"), rest)
    tool, _, deeper = rest.partition(".")
    return walk((state.get("tool_results") or {}).get(tool), deeper)


def holds(condition: dict[str, Any] | None, context: dict[str, Any]) -> bool:
    """``{ref, op: value}``, ``{all: [...]}`` or ``{any: [...]}``.

    A condition on a null value (a skipped step, a missing key) is false, ``ne`` included, so a
    step conditioned on a skipped step's output is skipped too. Only ``eq: null`` holds for null.
    """
    if condition is None:
        return True
    if "all" in condition:
        return all(holds(inner, context) for inner in condition["all"])
    if "any" in condition:
        return any(holds(inner, context) for inner in condition["any"])
    value = resolve(condition["ref"], context)
    op, expected = next((k, v) for k, v in condition.items() if k != "ref")
    if value is None:
        return op == "eq" and expected is None
    if op == "eq":
        return value == expected
    if op == "ne":
        return value != expected
    if op == "in":
        return value in expected
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return {"lt": value < expected, "le": value <= expected, "gt": value > expected, "ge": value >= expected}[op]


def as_text(value: Any) -> str:
    """How a value reads inside a prompt or a question: strings as they are, lists joined, the rest as JSON."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(item, (str, int, float)) for item in value):
        return ", ".join(str(item) for item in value)
    return json.dumps(value, ensure_ascii=False, indent=2)


def render(text: str, values: dict[str, Any]) -> str:
    """Fill ``{{name.path}}`` placeholders from ``values``; an unknown name stays as written."""

    def replace(match: re.Match) -> str:
        name = match.group(1)
        head, _, rest = name.partition(".")
        if head not in values:
            return match.group(0)
        return as_text(walk(values[head], rest))

    return TEMPLATE.sub(replace, text)


def step_inputs(step: Step, context: dict[str, Any]) -> dict[str, Any]:
    """What a step receives: its ``input`` references resolved.

    A tool step has no ``input``; it gets ``items`` (its resolved ``for_each`` list, or None),
    ``arguments`` (references resolved, literals as written) and ``templates`` (arguments that
    are filled per item, kept apart so a resolved value is never read as a template).
    """
    if step.type != "tool":
        return {name: resolve(ref, context) for name, ref in step.input.items()}
    items = None
    if step.for_each:
        items = resolve(step.for_each["in"], context)
    arguments = {}
    templates = {}
    for name, value in step.arguments.items():
        if is_reference(value):
            arguments[name] = resolve(value, context)
        elif isinstance(value, str) and TEMPLATE.search(value):
            templates[name] = value
        else:
            arguments[name] = value
    return {"items": items, "arguments": arguments, "templates": templates}


def fill_template(template: str, values: dict[str, Any]) -> Any:
    """A tool argument for one item: a lone ``{{item.path}}`` keeps the value's type, anything else is text."""
    whole = TEMPLATE.fullmatch(template.strip())
    if whole is None:
        return render(template, values)
    head, _, rest = whole.group(1).partition(".")
    if head not in values:
        return template
    return walk(values[head], rest)
