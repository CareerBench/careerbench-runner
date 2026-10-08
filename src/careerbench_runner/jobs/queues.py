"""Celery queue names, one per workstream.

The core has three: ``gen`` (conversations, unless an interface declares its
own queue), ``eval`` (judging) and ``default`` (everything else). A target
interface may name another generation queue (an agent-driven advisor might run on
``gen.agent``) and a deployment may add queues of its own through
``settings.EXTRA_QUEUES`` (a ``provision`` queue for runtimes it starts, say). Generation tasks are routed at dispatch
time from the job's target interface; everything else routes by task name in
``CELERY_TASK_ROUTES``.
"""
from __future__ import annotations

from django.conf import settings

GEN = "gen"
"""The generation queue interfaces use unless they declare their own."""
EVAL = "eval"
DEFAULT = "default"


def known_queues() -> tuple[str, ...]:
    """Every queue this deployment uses: the core's, the interfaces', the settings'."""
    from careerbench_runner.targets.registry import registry

    seen: dict[str, None] = {GEN: None, EVAL: None, DEFAULT: None}
    for interface in registry.all():
        seen.setdefault(interface.queue, None)
    for queue in getattr(settings, "EXTRA_QUEUES", ()):
        seen.setdefault(queue, None)
    return tuple(seen)


def gated_queues() -> tuple[str, ...]:
    """Queues with an admission cap: every generation queue plus ``eval``."""
    from careerbench_runner.targets.registry import registry

    generation = {GEN: None, **{i.queue: None for i in registry.all()}}
    return (*generation, EVAL)


def queue_for_interface(key: str) -> str:
    """Generation queue for a target interface (``UnknownTargetInterface`` if unregistered)."""
    from careerbench_runner.targets.registry import registry

    return registry.get(key).queue


def concurrency_setting_name(queue: str) -> str:
    """``gen.mcp`` → ``MAX_CONCURRENT_GEN_MCP``: the admission cap setting for a queue."""
    return "MAX_CONCURRENT_" + queue.upper().replace(".", "_")
