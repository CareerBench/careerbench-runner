"""System checks for registered target interfaces (``manage.py check``).

A misconfigured interface fails at startup, with a message naming it,
instead of at the first conversation.
"""
from __future__ import annotations

from django.core.checks import Error, Tags, Warning, register

from careerbench_runner.targets.protocol import TargetSession
from careerbench_runner.targets.registry import TargetInterface, registry


@register(Tags.compatibility)
def check_target_interfaces(app_configs, **kwargs):
    problems = []
    interfaces = registry.all()
    if not interfaces:
        problems.append(
            Warning(
                "No target interfaces are registered: jobs cannot run until an interface app is installed.",
                hint="Add an interface app to INSTALLED_APPS (docs: Writing a target interface).",
                id="targets.W001",
            )
        )
        return problems

    defaults = [p for p in interfaces if p.is_default]
    if len(defaults) > 1:
        problems.append(
            Error(
                f"At most one target interface may set is_default; found {len(defaults)}.",
                hint="Jobs submitted without a target_id use the default interface's default_target().",
                id="targets.E002",
            )
        )

    for interface in interfaces:
        where = f"{type(interface).__module__}.{type(interface).__name__}"
        if not isinstance(getattr(interface, "key", None), str) or not interface.key:
            problems.append(Error(f"{where}: `key` must be a non-empty string.", id="targets.E003"))
        if not isinstance(getattr(interface, "queue", None), str) or not interface.queue:
            problems.append(Error(f"{where}: `queue` must be a non-empty string.", id="targets.E004"))
        try:
            backend = interface.session_class()
        except Exception as exc:  # noqa: BLE001 - report, do not crash checks
            problems.append(Error(f"{where}: session_class() raised {exc!r}.", id="targets.E005"))
        else:
            if not (isinstance(backend, type) and issubclass(backend, TargetSession)):
                problems.append(
                    Error(
                        f"{where}: session_class() must return a TargetSession subclass, got {backend!r}.",
                        id="targets.E005",
                    )
                )
        if interface.is_default and interface.default_target() is None:
            problems.append(
                Error(f"{where}: is_default interfaces must implement default_target().", id="targets.E007")
            )
    return problems


__all__ = ["check_target_interfaces", "TargetInterface"]
