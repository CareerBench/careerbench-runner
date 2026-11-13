"""Target interfaces are plugins; the registry is how the rest of CareerBench Runner finds them.

An interface is a Django app whose ``AppConfig.ready()`` calls
``registry.register(MyInterface)``. From then on generation dispatch, admission
control, target creation and the conversation runner all go through the
interface instead of branching on a string. Adding an interface touches nothing
outside its app.

Minimal interface::

    class EchoInterface(TargetInterface):
        \"\"\"Replies with the learner's own words; for tests.\"\"\"
        key = "echo"
        queue = queues.GEN
        def session_class(self):
            return EchoSession            # a TargetSession

Everything else is a hook with a default: a static endpoint is created ready,
has nothing to describe, is torn down by flipping its status, accepts no
per-job options and adds nothing to the persona prompt. An interface that
provisions its own runtimes overrides the creation, description and teardown
hooks and keeps its rows in its own app.

``manage.py check`` validates every registered interface (``targets/checks.py``)
and ``targets.testing`` has contract tests an interface's own test suite can inherit.
"""
from __future__ import annotations

import inspect
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, ClassVar

from careerbench_runner.targets.protocol import AdvisorTurn, TargetSession

if TYPE_CHECKING:
    from django.contrib.admin.options import InlineModelAdmin

    from careerbench_runner.content.models import GoalDefinition
    from careerbench_runner.jobs.models import Transcript
    from careerbench_runner.targets.models import Target
    from careerbench_runner.targets.schemas import TargetCreateSchema


class UnknownTargetInterface(ValueError):
    """No registered interface for this key (typo, or its app is not installed)."""


class TargetInterface:
    """What a target interface tells CareerBench Runner about itself. Subclass and register.

    The class docstring's first paragraph is the interface's description in the
    API (``GET /api/targets/interfaces``) and the admin, so write it for the
    person choosing an interface.
    """

    key: ClassVar[str]
    """Stable identifier stored on ``Target.interface`` (``echo``, ``my_advisor``...)."""

    label: ClassVar[str] = ""
    """Human name for admin and docs; defaults to ``key``."""

    queue: ClassVar[str]
    """Celery queue that runs this interface's conversations (see ``jobs.queues``)."""

    is_default: ClassVar[bool] = False
    """The interface whose ``default_target()`` serves jobs submitted without a target_id."""

    # ── the conversation ─────────────────────────────────────────────────────

    def session_class(self) -> type[TargetSession]:
        """The session that runs one conversation. A method so heavy imports stay lazy."""
        raise NotImplementedError(f"{type(self).__name__} must implement session_class()")

    def create_session(self, transcript: Transcript, **kwargs: Any) -> TargetSession:
        return self.session_class()(transcript, **kwargs)

    def persona_prompt_addendum(self) -> str:
        """Text appended to the persona's system prompt for this advisor (UI conventions, say)."""
        return ""

    # ── the target's life ────────────────────────────────────────────────────

    def default_target(self) -> dict[str, Any] | None:
        """Field values for the target created on first use when ``is_default``."""
        return None

    def create_target(self, payload: TargetCreateSchema) -> Target:
        """Create the row for ``POST /api/targets``. Default: a static endpoint, ready at once.

        Raise ``ValueError`` for a bad payload (the API answers 400). An interface
        that starts its own runtimes reads ``payload.options`` here and queues the
        work, leaving the target ``provisioning``.
        """
        from careerbench_runner.targets.enums import TargetStatus
        from careerbench_runner.targets.models import Target

        if payload.options:
            raise ValueError(f"{self.key} targets take no options; give a name, the interface and a url")
        if not payload.url:
            raise ValueError("Static targets need a url")
        return Target.objects.create(
            name=payload.name, interface=self.key, url=payload.url.rstrip("/"), status=TargetStatus.READY
        )

    def describe(self, target: Target) -> dict[str, Any] | None:
        """Interface-specific detail shown as ``details`` on the target (None: nothing to add)."""
        return None

    def request_teardown(self, target: Target, *, force: bool = False) -> None:
        """Make the target unusable and release whatever it holds. Default: flip the status."""
        from careerbench_runner.targets.enums import TargetStatus
        from careerbench_runner.targets.models import Target

        Target.objects.filter(pk=target.pk).update(status=TargetStatus.TORN_DOWN)

    def create_job_target(self, name: str, previous: Target | None = None) -> Target:
        """Start a target for one dataset; the Explorer offers it on the dataset form when overridden.

        Optional. Create the row as ``create_target`` would, queueing any work with
        ``transaction.on_commit``: the job is built in the same transaction, and
        ``TargetService.mark_ready`` dispatches it once the target is up. ``previous``
        is the dataset's earlier target, now gone, when a resume needs a new one:
        start the same thing it ran (the same pinned content, say).
        """
        raise NotImplementedError(f"{type(self).__name__} starts no targets per dataset")

    @property
    def offers_job_targets(self) -> bool:
        return type(self).create_job_target is not TargetInterface.create_job_target

    def admin_inlines(self) -> tuple[type[InlineModelAdmin], ...]:
        """Inlines the Target admin shows for targets of this interface."""
        return ()

    # ── what a job may ask for ───────────────────────────────────────────────

    def validate_goals(self, goals: Sequence[GoalDefinition]) -> None:
        """Reject goals this advisor cannot run (``ValueError``); called at job submission."""
        return None

    def validate_target_options(self, options: Mapping[str, Any] | None) -> dict[str, Any]:
        """Normalise a job's ``target_options`` for this interface; ``ValueError`` if invalid.

        Default: no options are accepted; ``echo`` accepts a reply ``prefix``.
        """
        if options:
            raise ValueError(f"{self.key} targets accept no target_options")
        return {}

    def describe_target_options(self, options: Mapping[str, Any] | None) -> str:
        """A short label for a job's options, for the Explorer (empty when there is nothing to say)."""
        return ""

    # ── checking a configuration before it is saved ──────────────────────────

    def send_test_message(self, options: Mapping[str, Any], text: str) -> AdvisorTurn:
        """Send one learner message to the advisor that these creation ``options`` describe.

        Optional. It runs before any target, job or transcript exists, so it can't reuse a
        session. The Explorer shows its "Send a test message" button only for interfaces that
        override this. Raise ``ValueError`` with a readable reason when the options are invalid
        or the call fails. For a paid advisor this is one real, billed call.
        """
        raise NotImplementedError(f"{type(self).__name__} has no test message")

    @property
    def can_send_test_message(self) -> bool:
        return type(self).send_test_message is not TargetInterface.send_test_message

    # ── introspection ────────────────────────────────────────────────────────

    @property
    def display_name(self) -> str:
        return self.label or self.key

    @property
    def description(self) -> str:
        """First paragraph of the class docstring, one line."""
        doc = inspect.getdoc(type(self)) or ""
        first = doc.split("\n\n", 1)[0]
        return " ".join(first.split())

    def __repr__(self) -> str:
        return f"<{type(self).__name__} key={self.key!r} queue={self.queue!r}>"


class TargetRegistry:
    def __init__(self) -> None:
        self._interfaces: dict[str, TargetInterface] = {}

    def register(self, interface_cls: type[TargetInterface]) -> type[TargetInterface]:
        """Register an interface class (idempotent for the same class; usable as a decorator)."""
        interface = interface_cls()
        current = self._interfaces.get(interface.key)
        if current is not None and type(current) is not interface_cls:
            raise ValueError(
                f"Target interface {interface.key!r} is already registered by {type(current).__name__}"
            )
        self._interfaces[interface.key] = interface
        return interface_cls

    def unregister(self, key: str) -> None:
        self._interfaces.pop(key, None)

    def get(self, key: str) -> TargetInterface:
        try:
            return self._interfaces[key]
        except KeyError as exc:
            raise UnknownTargetInterface(
                f"Unknown target interface {key!r}; registered: {', '.join(self.keys()) or 'none'}"
            ) from exc

    def __contains__(self, key: object) -> bool:
        return key in self._interfaces

    def all(self) -> tuple[TargetInterface, ...]:
        return tuple(self._interfaces.values())

    def keys(self) -> tuple[str, ...]:
        return tuple(self._interfaces)

    def choices(self) -> list[tuple[str, str]]:
        """``(key, label)`` pairs for admin filters and forms."""
        return [(i.key, i.display_name) for i in self.all()]

    def default(self) -> TargetInterface | None:
        """The ``is_default`` interface, or None when this deployment has none."""
        defaults = [i for i in self.all() if i.is_default]
        if len(defaults) > 1:
            raise LookupError(f"At most one target interface may set is_default; found {len(defaults)}")
        return defaults[0] if defaults else None

    def for_queue(self, queue: str) -> tuple[str, ...]:
        return tuple(i.key for i in self.all() if i.queue == queue)


registry = TargetRegistry()
"""The process-wide registry, populated by each interface's ``AppConfig.ready()``."""
