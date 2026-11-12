"""An eval's ``output.schema.json``: the shape its judge returns, verdict included.

A judge normally returns ``{passed, reasoning}``. An eval may ship an ``output.schema.json``
next to ``judge.md`` instead: the judge then returns JSON in that shape, so its working (the
facts it read off the conversation, what its tools returned, each step of the rubric) comes
back as data next to the verdict. The schema must require ``passed`` and ``reasoning``; it may
add ``applicable`` so the judge can rule the eval not applicable itself. The runner checks the
output against the schema, reads the verdict from those fields, and keeps the whole output as
the result's ``details``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from anthropic import transform_schema
from jsonschema import Draft202012Validator

from careerbench_runner.llm.errors import ToolLoopError

VERDICT_FIELDS = ("passed", "reasoning")


@dataclass(frozen=True)
class StructuredVerdict:
    """A judge's verdict from an eval with an output.schema.json, with everything it returned."""

    applicable: bool
    passed: bool | None
    reasoning: str
    details: dict[str, Any]
    tool_calls: list[dict[str, Any]] = field(default_factory=list)


def schema_problem(schema: dict[str, Any]) -> str | None:
    """Why ``schema`` can't be a judge's output format, or None."""
    required = set(schema.get("required") or [])
    missing = [name for name in VERDICT_FIELDS if name not in required]
    if missing:
        return f"output.schema.json must require {', '.join(missing)}"
    applicable = (schema.get("properties") or {}).get("applicable")
    if applicable is not None and applicable.get("type") != "boolean":
        return "output.schema.json: applicable must be a boolean"
    try:
        transform_schema(schema)
    except Exception as exc:  # noqa: BLE001 - the SDK asserts on what structured outputs can't take
        return f"structured outputs can't take output.schema.json ({exc}); write nullable fields as anyOf"
    return None


def output_schema_problem(eval_definition) -> str | None:
    """Why the eval's output.schema.json can't be used, or None (also None without one)."""
    if not eval_definition.output_schema:
        return None
    problem = schema_problem(eval_definition.output_schema)
    return f"{eval_definition.slug}: {problem}" if problem else None


def read_output(output: dict[str, Any], schema: dict[str, Any], tool_calls: list[dict[str, Any]]) -> StructuredVerdict:
    """The verdict in a judge's structured output; raises ``ToolLoopError`` (with the calls) when it's unusable.

    Structured outputs keep the shape, but the eval's schema may say more (enums, lengths) than
    the API enforces, so the output is checked against it here.
    """
    error = next(iter(sorted(Draft202012Validator(schema).iter_errors(output), key=lambda e: list(e.path))), None)
    if error is not None:
        where = ".".join(str(part) for part in error.path) or "(root)"
        raise ToolLoopError(f"the judge's output doesn't match output.schema.json at {where}: {error.message}", tool_calls, output)
    applicable = output.get("applicable") is not False
    passed = output.get("passed")
    if applicable and not isinstance(passed, bool):
        raise ToolLoopError("the judge's output is applicable but passed is neither true nor false", tool_calls, output)
    return StructuredVerdict(
        applicable=applicable,
        passed=passed if applicable else None,
        reasoning=str(output.get("reasoning") or "").strip(),
        details=output,
        tool_calls=tool_calls,
    )
