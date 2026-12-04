"""Tool servers: the MCP endpoints behind the servers an eval's llm and tool steps name.

Bench content names a server and the tools a step may call (an llm step's ``tools``, a tool
step's ``server`` and ``tool`` in ``eval.yml``); it never says where the server is. The
deployment binds each name to a URL and a token (static, or OAuth kept fresh by ``tool_auth``)
in ``JUDGE_TOOL_SERVERS``. llm steps reach the server through Anthropic's MCP connector, so
they run only on Anthropic models; tool steps call it from the Runner itself, so the Runner's
own network must reach the URL. An eval runs only where every server it names is bound and
authenticated (unless the binding sets ``auth: none`` for a deliberately open server).
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.conf import settings

TOOL_PROVIDER = "anthropic"
SETTINGS_HINT = "under Explorer → Settings"


def server_names(tools: list[dict[str, Any]] | None) -> list[str]:
    return [str(entry["server"]) for entry in tools or []]


def eval_server_names(eval_definition) -> list[str]:
    """Every server the eval's llm and tool steps call, once each."""
    names: list[str] = []
    for step in ((getattr(eval_definition, "dag", None) or {}).get("steps") or {}).values():
        names += server_names(step.get("tools"))
        if step.get("type") == "tool" and step.get("server"):
            names.append(str(step["server"]))
    return list(dict.fromkeys(names))


def called_tools(eval_definition) -> dict[str, set[str]]:
    """``{server: tools}`` the eval's llm steps may call and its tool steps call."""
    called: dict[str, set[str]] = {}
    for step in ((getattr(eval_definition, "dag", None) or {}).get("steps") or {}).values():
        for entry in step.get("tools") or []:
            server = str(entry["server"])
            called.setdefault(server, set()).update(str(tool) for tool in entry.get("allow") or [])
        if step.get("type") == "tool" and step.get("server") and step.get("tool"):
            server = str(step["server"])
            called.setdefault(server, set()).add(str(step["tool"]))
    return called


def dag_problem(eval_definition, slots: list[dict[str, Any]] | None = None) -> str | None:
    """Why this deployment can't run a DAG eval (``slots``: the judge slots, when known), or None."""
    from careerbench_runner.evals.dag.spec import SpecError, parse_spec
    from careerbench_runner.llm.decision_factory import decision_client_class, decision_model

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
            try:
                provider, _model = decision_model(step.model)
                problem = decision_client_class(provider).configuration_problem()
            except ValueError as exc:
                return f"{slug}: decision step {step.id!r}: {exc}"
            if problem:
                return f"{slug} has a decision step, and {problem}"
        if step.type == "python" and not settings.DAG_PYTHON_STEPS_ENABLED:
            return f"{slug} has a python step, and DAG_PYTHON_STEPS_ENABLED is off"
    unpinned_llm = any(step.type == "llm" and not step.model for step in spec.steps.values())
    if unpinned_llm and slots and any(slot["provider"] != TOOL_PROVIDER for slot in slots):
        return f"{slug} has llm steps that run on the judge slots' models, so every judge must be {TOOL_PROVIDER}"
    return None


def unbound_servers(eval_definition) -> list[str]:
    bound = settings.JUDGE_TOOL_SERVERS
    return [name for name in eval_server_names(eval_definition) if name not in bound]


def binding_needs_auth(endpoint: dict[str, Any]) -> bool:
    """True when a bound server has no usable credentials and is not marked open."""
    if endpoint.get("auth") == "none":
        return False
    if endpoint.get("authorization_token") or "oauth" in endpoint:
        return False
    return True


def auth_missing_servers(eval_definition) -> list[str]:
    """Servers this eval names that are bound but have neither a token nor oauth (and not ``auth: none``)."""
    bound = settings.JUDGE_TOOL_SERVERS
    missing = []
    for name in eval_server_names(eval_definition):
        endpoint = bound.get(name)
        if endpoint is not None and binding_needs_auth(endpoint):
            missing.append(name)
    return missing


def configuration_problem(eval_definition) -> str | None:
    """Why tool-server binding blocks this eval on this deployment, or None."""
    unbound = unbound_servers(eval_definition)
    if unbound:
        names = ", ".join(unbound)
        verb = "is" if len(unbound) == 1 else "are"
        return (
            f"Eval {eval_definition.slug!r} can't run: tool server {names} {verb} not configured. "
            f"Add its URL (and API key) {SETTINGS_HINT}."
        )
    missing = auth_missing_servers(eval_definition)
    if missing:
        names = ", ".join(missing)
        return (
            f"Eval {eval_definition.slug!r} can't run: tool server {names} has no API key. "
            f"Set it {SETTINGS_HINT}."
        )
    return None


def auth_failed_message(server: str, detail: str = "") -> str:
    """Runtime text when a tool server rejects authentication."""
    base = f"Tool server {server!r} rejected authentication"
    if detail:
        base = f"{base} ({detail})"
    return f"{base}. Check the API key or OAuth tokens {SETTINGS_HINT}."


def looks_like_auth_failure(text: str) -> bool:
    """Heuristic for tool-step HTTP / MCP bodies that mean bad credentials."""
    lowered = text.lower()
    markers = ("401", "403", "unauthorized", "authentication", "forbidden", "invalid api key", "invalid token")
    return any(marker in lowered for marker in markers)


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


def run_problem(eval_definition, slots: list[dict[str, Any]]) -> str | None:
    """Why this deployment can't run the eval with these judges, or None when it can."""
    problem = dag_problem(eval_definition, slots)
    if problem:
        return problem
    return configuration_problem(eval_definition)


def describe_tools(tools: list[dict[str, Any]] | None) -> str:
    """``server: tool, tool`` for each server a step calls, joined by ``; ``; empty when it calls none."""
    return "; ".join(f"{entry['server']}: {', '.join(entry['allow'])}" for entry in tools or [])


def endpoints(evals: Iterable) -> dict[str, str]:
    """``{name: url}`` of every server the evals call, recorded on the run; never a token."""
    urls = {}
    for eval_definition in evals:
        for name in eval_server_names(eval_definition):
            urls[name] = settings.JUDGE_TOOL_SERVERS[name]["url"]
    return urls


def find_unrunnable_evals(evals: Iterable) -> list[str]:
    """One line per published eval this deployment can't run (its steps or a tool server), for load-content."""
    problems = []
    for eval_definition in evals:
        problem = dag_problem(eval_definition)
        if problem:
            problems.append(f"evals/{problem}")
            continue
        config = configuration_problem(eval_definition)
        if config:
            problems.append(f"evals/{eval_definition.slug}: can't run here: {config}")
    return problems


def published_eval_counts_by_server() -> dict[str, int]:
    """How many published evals name each tool server (for Settings hints)."""
    from careerbench_runner.content.models import ContentStatus, EvalDefinition

    counts: dict[str, int] = {}
    for eval_definition in EvalDefinition.objects.filter(status=ContentStatus.PUBLISHED).only("dag"):
        for name in eval_server_names(eval_definition):
            counts[name] = counts.get(name, 0) + 1
    return counts
