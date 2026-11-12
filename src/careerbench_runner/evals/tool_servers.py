"""Tool servers: the MCP endpoints behind the servers an eval's prompts name.

Bench content names a server and the tools a prompt may call (the ``tools`` frontmatter of
``judge.md`` and ``applicability.md``); it never says where the server is. The deployment
binds each name to a URL and a token (static, or OAuth kept fresh by ``tool_auth``) in
``JUDGE_TOOL_SERVERS``. Judges reach the server through Anthropic's MCP connector, so an eval
whose prompts call tools runs only on Anthropic judges, and only where every server it names
is bound. So does an eval with an output.schema.json, whose structured output is Anthropic's.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.conf import settings

TOOL_PROVIDER = "anthropic"


def server_names(tools: list[dict[str, Any]] | None) -> list[str]:
    return [str(entry["server"]) for entry in tools or []]


def eval_server_names(eval_definition) -> list[str]:
    """Every server the eval's judge, applicability gate or llm steps call, once each."""
    names = server_names(eval_definition.judge_tools) + server_names(eval_definition.applicability_tools)
    for step in ((getattr(eval_definition, "dag", None) or {}).get("steps") or {}).values():
        names += server_names(step.get("tools"))
    return list(dict.fromkeys(names))


def dag_problem(eval_definition, slots: list[dict[str, Any]] | None = None) -> str | None:
    """Why this deployment can't run a DAG eval (``slots``: the judge slots, when known), or None."""
    from careerbench_runner.evals.dag.spec import SpecError, parse_spec

    if not getattr(eval_definition, "dag", None):
        return None
    slug = eval_definition.slug
    try:
        spec = parse_spec(eval_definition.dag)
    except SpecError as exc:
        return f"{slug}: eval.yml can't run: {exc}"
    for step in spec.steps.values():
        if step.type == "llm" and step.model and not step.model.startswith(f"{TOOL_PROVIDER}/"):
            return f"{slug}: llm step {step.id!r} pins {step.model}; llm steps run on {TOOL_PROVIDER} models"
        if step.type == "decision":
            model = step.model or settings.DECISION_MODEL
            if not model.startswith("fastino/"):
                return f"{slug}: decision step {step.id!r} uses {model}; decision steps run on fastino/* models"
            if not settings.FASTINO_API_KEY:
                return f"{slug} has a decision step, and FASTINO_API_KEY is not set"
        if step.type == "python" and not settings.DAG_PYTHON_STEPS_ENABLED:
            return f"{slug} has a python step, and DAG_PYTHON_STEPS_ENABLED is off"
    unpinned_llm = any(step.type == "llm" and not step.model for step in spec.steps.values())
    if unpinned_llm and slots and any(slot["provider"] != TOOL_PROVIDER for slot in slots):
        return f"{slug} has llm steps that run on the judge slots' models, so every judge must be {TOOL_PROVIDER}"
    return None


def unbound_servers(eval_definition) -> list[str]:
    bound = settings.JUDGE_TOOL_SERVERS
    return [name for name in eval_server_names(eval_definition) if name not in bound]


def bind(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The prompt's tools with each server's endpoint: ``[{name, url, authorization_token?, allow}]``."""
    from careerbench_runner.evals.tool_auth import access_token

    bound = []
    for entry in tools or []:
        name = str(entry["server"])
        endpoint = settings.JUDGE_TOOL_SERVERS.get(name)
        if endpoint is None:
            raise ValueError(f"tool server {name!r} is not bound in JUDGE_TOOL_SERVERS")
        server = {"name": name, "url": endpoint["url"], "allow": list(entry["allow"])}
        token = access_token(name)  # may refresh an OAuth token, so bind from sync code
        if token:
            server["authorization_token"] = token
        bound.append(server)
    return bound


def run_problem(eval_definition, slots: list[dict[str, Any]], applicability_provider: str) -> str | None:
    """Why this deployment can't run the eval with these judges, or None when it can."""
    from careerbench_runner.evals.output_schema import output_schema_problem

    problem = output_schema_problem(eval_definition) or dag_problem(eval_definition, slots)
    if problem:
        return problem
    unbound = unbound_servers(eval_definition)
    if unbound:
        return f"{eval_definition.slug} calls tool server {', '.join(unbound)}, which JUDGE_TOOL_SERVERS doesn't bind"
    if eval_definition.output_schema and any(slot["provider"] != TOOL_PROVIDER for slot in slots):
        return f"{eval_definition.slug} has an output.schema.json, so every judge must be {TOOL_PROVIDER}"
    if eval_definition.judge_tools and any(slot["provider"] != TOOL_PROVIDER for slot in slots):
        return f"{eval_definition.slug} calls tools, so every judge must be {TOOL_PROVIDER}"
    if eval_definition.applicability_tools and applicability_provider != TOOL_PROVIDER:
        return f"{eval_definition.slug}'s applicability gate calls tools, so it must run on {TOOL_PROVIDER}"
    return None


def describe_tools(tools: list[dict[str, Any]] | None) -> str:
    """``server: tool, tool`` for each server a prompt calls, joined by ``; ``; empty when it calls none."""
    return "; ".join(f"{entry['server']}: {', '.join(entry['allow'])}" for entry in tools or [])


def endpoints(evals: Iterable) -> dict[str, str]:
    """``{name: url}`` of every server the evals call, recorded on the run; never a token."""
    urls = {}
    for eval_definition in evals:
        for name in eval_server_names(eval_definition):
            urls[name] = settings.JUDGE_TOOL_SERVERS[name]["url"]
    return urls


def find_unrunnable_evals(evals: Iterable) -> list[str]:
    """One line per published eval this deployment can't run (output schema or tool server), for load-content."""
    from careerbench_runner.evals.output_schema import output_schema_problem

    problems = []
    for eval_definition in evals:
        problem = output_schema_problem(eval_definition) or dag_problem(eval_definition)
        if problem:
            problems.append(f"evals/{problem}")
            continue
        unbound = unbound_servers(eval_definition)
        if unbound:
            problems.append(
                f"evals/{eval_definition.slug}: can't run here: tool server {', '.join(unbound)} "
                "isn't bound in JUDGE_TOOL_SERVERS"
            )
    return problems
