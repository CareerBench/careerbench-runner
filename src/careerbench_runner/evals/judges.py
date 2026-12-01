"""Which judge calls score each eval: its own ``judge_config``, or one panel for every eval.

A *slot* is one judge call per conversation × eval pair: ``{provider, model_identifier, effort,
vote_index}``. ``vote_index`` tells repeated votes by the same model apart (a majority vote of
three is three slots on one model, indexes 0, 1 and 2), so each gets its own EvalResult row.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.conf import settings

from careerbench_runner.content.models import EvalDefinition

JUDGE_SOURCE_CONFIGURED = "configured"
JUDGE_SOURCE_OVERRIDE = "override"

# Providers the judge clients call directly; any other ``vendor/model`` goes through OpenRouter.
DIRECT_PROVIDERS = frozenset({"anthropic", "openai", "vertexai"})

# The content schema allows more effort levels than the judge clients; map to the nearest one.
EFFORT_FOR_CLIENT = {
    "none": "none",
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "high",
    "max": "high",
}


def judge_from_model(model: str, effort: str | None) -> dict[str, Any]:
    """``anthropic/claude-opus-4-6`` → ``{"provider": "anthropic", "model_identifier": "claude-opus-4-6"}``."""
    vendor, _separator, name = model.partition("/")
    vendor = vendor.strip().lower()
    if vendor == "vertexai" and not settings.VERTEXAI_JUDGES_ENABLED:
        raise ValueError("vertexai judges are disabled (VERTEXAI_JUDGES_ENABLED)")
    if vendor in DIRECT_PROVIDERS:
        judge: dict[str, Any] = {"provider": vendor, "model_identifier": name.strip()}
    else:
        judge = {"provider": "openrouter", "model_identifier": model.strip()}
    if effort:
        judge["effort"] = EFFORT_FOR_CLIENT.get(str(effort).lower(), str(effort).lower())
    return judge


def number_votes(judges: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy the judges, giving each repeat of the same provider and model the next ``vote_index``."""
    seen: dict[tuple[str, str], int] = {}
    slots = []
    for judge in judges:
        key = (judge["provider"], judge["model_identifier"])
        vote_index = seen.get(key, 0)
        seen[key] = vote_index + 1
        slots.append({**judge, "vote_index": vote_index})
    return slots


def slots_from_judge_config(config: dict[str, Any]) -> list[dict[str, Any]]:
    """single: one slot. majority_vote: ``votes`` slots on one model. panel: one slot per judge (3 or 5)."""
    kind = config.get("type")
    if kind == "single":
        return number_votes([judge_from_model(config["model"], config.get("effort"))])
    if kind == "majority_vote":
        votes = int(config.get("votes") or 1)
        judge = judge_from_model(config["model"], config.get("effort"))
        return number_votes([judge] * votes)
    if kind == "panel":
        judges = []
        for member in config.get("judges") or []:
            judges.append(judge_from_model(member["model"], member.get("effort")))
        return number_votes(judges)
    raise ValueError(f"Unknown judge_config type: {kind!r}")


def resolve_eval_judges(evals: Iterable[EvalDefinition], judge_source: str) -> dict[str, list[dict[str, Any]]]:
    """The slots of every eval that brings its own judge, keyed by content id (as a string).

    Empty for an override run, and for evals without a ``judge_config`` (they use the run's panel).
    """
    if judge_source != JUDGE_SOURCE_CONFIGURED:
        return {}
    resolved = {}
    for eval_definition in evals:
        if not eval_definition.judge_config:
            continue
        resolved[str(eval_definition.content_id)] = slots_from_judge_config(eval_definition.judge_config)
    return resolved


def slots_for(run: Any, eval_definition: EvalDefinition) -> list[dict[str, Any]]:
    """The judge calls one pair of this run makes for this eval."""
    configured = (run.eval_judges or {}).get(str(eval_definition.content_id))
    if configured:
        return configured
    return number_votes(run.judges or [])


def eval_judge_slots(eval_definition: EvalDefinition, judge_source: str, panel: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The judge calls one conversation × eval pair makes, matching what ``EvalRunSubmissionService`` stores."""
    if judge_source == JUDGE_SOURCE_CONFIGURED and eval_definition.judge_config:
        return slots_from_judge_config(eval_definition.judge_config)
    return number_votes(panel)


def gate_slot(provider: str, model: str) -> dict[str, Any]:
    """The run's applicability model as the one slot of a gate without its own judge_config."""
    return {"provider": provider, "model_identifier": model, "vote_index": 0}


def has_own_gate(eval_definition: EvalDefinition, judge_source: str) -> bool:
    """True when this eval's gate runs on the judge_config in its applicability.md."""
    return bool(
        judge_source == JUDGE_SOURCE_CONFIGURED
        and eval_definition.applicability_body.strip()
        and eval_definition.applicability_judge_config
    )


def resolve_eval_gates(evals: Iterable[EvalDefinition], judge_source: str) -> dict[str, list[dict[str, Any]]]:
    """The gate slots of every eval whose applicability.md brings its own judge, keyed by content id.

    Empty for an override run, and for gates without one (they use the run's applicability model).
    """
    resolved = {}
    for eval_definition in evals:
        if has_own_gate(eval_definition, judge_source):
            resolved[str(eval_definition.content_id)] = slots_from_judge_config(eval_definition.applicability_judge_config)
    return resolved


def gate_slots_for(run: Any, eval_definition: EvalDefinition, default: dict[str, Any]) -> list[dict[str, Any]]:
    """The applicability calls one pair of this run makes; ``default`` is the run's applicability model (``gate_slot``)."""
    configured = (run.gate_slots or {}).get(str(eval_definition.content_id))
    if configured:
        return configured
    return [default]


def eval_gate_slots(eval_definition: EvalDefinition, judge_source: str, default: dict[str, Any]) -> list[dict[str, Any]]:
    """The applicability calls one pair makes, matching what ``EvalRunSubmissionService`` stores."""
    if has_own_gate(eval_definition, judge_source):
        return slots_from_judge_config(eval_definition.applicability_judge_config)
    return [default]


def describe_slots(slots: list[dict[str, Any]], config: dict[str, Any] | None = None) -> str:
    """"Majority vote of 3 · claude-opus-4-6 (high)" and the like, for the UI."""
    if not slots:
        return "No judges"
    first = slots[0]
    model = first["model_identifier"]
    effort = first.get("effort")
    model_text = f"{model} ({effort})" if effort else model
    kind = (config or {}).get("type")
    if kind == "majority_vote":
        return f"Majority vote of {len(slots)} · {model_text}"
    if len(slots) == 1:
        return f"Single judge · {model_text}"
    return f"Panel of {len(slots)}"
