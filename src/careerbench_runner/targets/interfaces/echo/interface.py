"""The reference target interface: an advisor that repeats the learner."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from careerbench_runner.jobs import queues
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.protocol import AdvisorTurn, TargetSession
from careerbench_runner.targets.registry import TargetInterface

DEFAULT_TARGET_NAME = "echo"
DEFAULT_TARGET_URL = "http://echo.invalid"


class EchoInterface(TargetInterface):
    """Replies with the learner's own words. The reference interface: a fresh checkout
    runs against it with no AI coach of its own, and it is the fixture the test suite
    drives every hook with. Static targets only; the url is not contacted. Jobs may
    pass ``target_options={"prefix": "..."}`` to prepend a phrase to every reply.

    A real deployment installs an interface app for its AI coach and, if that app
    sets ``is_default``, leaves this one out of ``INSTALLED_APPS`` (the settings
    checks allow one default at a time).
    """

    key = "echo"
    label = "Echo (reference)"
    queue = queues.GEN
    is_default = True

    def session_class(self) -> type[TargetSession]:
        from careerbench_runner.targets.interfaces.echo.session import EchoSession

        return EchoSession

    def default_target(self) -> dict[str, Any]:
        return {"name": DEFAULT_TARGET_NAME, "interface": self.key, "url": DEFAULT_TARGET_URL, "status": TargetStatus.READY}

    def persona_prompt_addendum(self) -> str:
        return "\n\n## The advisor\nIt repeats what you say back to you; do not be surprised, keep pursuing your goal."

    def validate_target_options(self, options: Mapping[str, Any] | None) -> dict[str, Any]:
        options = dict(options or {})
        unknown = set(options) - {"prefix"}
        if unknown:
            raise ValueError(f"echo targets accept only `prefix` in target_options (got {', '.join(sorted(unknown))})")
        if "prefix" in options and not isinstance(options["prefix"], str):
            raise ValueError("echo target_options.prefix must be a string")
        return options

    def describe_target_options(self, options: Mapping[str, Any] | None) -> str:
        prefix = (options or {}).get("prefix")
        return f"echo, prefix {prefix!r}" if prefix else ""

    def send_test_message(self, options: Mapping[str, Any], text: str) -> AdvisorTurn:
        if options:
            raise ValueError("echo targets take no options")
        return AdvisorTurn(advisor_text=f"You said: {text}", latency_data={"total_duration_ms": 0})
