"""Target lookup, registration and teardown.

Interface-specific behaviour (which session, how a target is created or torn
down, what a job may pass as options) comes from the target interface in
:mod:`targets.registry`; this module only knows the ``Target`` row.
"""
from __future__ import annotations

import logging
import uuid

from django.utils import timezone
from django.utils.text import slugify

from careerbench_runner.jobs.enums import TranscriptStatus
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.registry import TargetInterface, UnknownTargetInterface, registry
from careerbench_runner.targets.schemas import TargetCreateSchema, TargetOutputSchema, TargetRefSchema

logger = logging.getLogger(__name__)


class TargetNotFound(ValueError):
    """Raised when a target_id does not match any Target."""


class NoDefaultTarget(ValueError):
    """Raised when a job names no target and no registered interface is the default."""


class TargetBusy(ValueError):
    """Raised when tearing down a target that still has pending or running transcripts."""


class TargetCapReached(ValueError):
    """Raised by an interface that refuses to create another target for capacity reasons (429)."""


class TargetService:
    """Resolve, list and register targets."""

    def default(self) -> Target:
        """The target jobs use when they name none.

        Built on first use from the default interface's ``default_target()``
        (``echo`` in a plain checkout), so payloads
        without ``target_id`` keep working unchanged. A deployment whose
        interfaces set no default has no default target: pass ``target_id``.
        """
        interface = registry.default()
        if interface is None:
            raise NoDefaultTarget(
                "No target interface in this deployment is the default; pass target_id "
                "(GET /api/targets lists them)"
            )
        spec = dict(interface.default_target() or {})
        name = spec.pop("name")
        target, _ = Target.objects.get_or_create(name=name, defaults=spec)
        if target.interface != interface.key:
            # POST /api/targets can take the name first; never route jobs to the wrong interface.
            raise NoDefaultTarget(
                f"Target {name!r} belongs to interface {target.interface!r}, not the default "
                f"{interface.key!r}; rename it or pass target_id"
            )
        return target

    def resolve(self, target_id: uuid.UUID | None) -> Target:
        if target_id is None:
            return self.default()
        try:
            return Target.objects.get(uuid=target_id)
        except Target.DoesNotExist as exc:
            raise TargetNotFound(f"Target not found: {target_id}") from exc

    def create(self, payload: TargetCreateSchema) -> Target:
        """Register a target through its interface: static ones are ready at once, others are queued."""
        if Target.objects.filter(name=payload.name).exists():
            raise ValueError(f"Target name already exists: {payload.name}")
        try:
            interface = registry.get(payload.interface)
        except UnknownTargetInterface as exc:
            raise ValueError(str(exc)) from exc
        return interface.create_target(payload)

    def create_for_job(self, interface: TargetInterface, job_name: str, previous: Target | None = None) -> Target:
        """A target only this dataset uses, named after it; torn down when the dataset ends."""
        name = f"{slugify(job_name)[:200] or 'dataset'}-{uuid.uuid4().hex[:8]}"
        target = interface.create_job_target(name, previous=previous)
        Target.objects.filter(pk=target.pk).update(job_scoped=True)
        target.job_scoped = True
        return target

    def mark_ready(self, target: Target, url: str) -> None:
        """A provisioning target is up: record where, then start the datasets waiting for it."""
        from careerbench_runner.jobs.enums import JobStatus
        from careerbench_runner.jobs.models import SyntheticJob
        from careerbench_runner.jobs.services import JobDispatcher

        updated = Target.objects.filter(pk=target.pk, status=TargetStatus.PROVISIONING).update(
            url=url, status=TargetStatus.READY
        )
        if not updated:
            return
        dispatcher = JobDispatcher()
        for job in SyntheticJob.objects.filter(target=target, status=JobStatus.PENDING):
            dispatcher.dispatch(list(job.transcripts.filter(status=TranscriptStatus.PENDING)))

    def mark_failed(self, target: Target, reason: str) -> None:
        """A provisioning target never came up: fail the conversations waiting for it."""
        from careerbench_runner.jobs.enums import JobStatus
        from careerbench_runner.jobs.models import SyntheticJob
        from careerbench_runner.jobs.services import JobStatusReconciler

        updated = Target.objects.filter(pk=target.pk, status=TargetStatus.PROVISIONING).update(
            status=TargetStatus.FAILED
        )
        if not updated:
            return
        logger.warning("Target %s failed to start: %s", target.name, reason)
        for job in SyntheticJob.objects.filter(target=target, status=JobStatus.PENDING):
            waiting = job.transcripts.filter(status=TranscriptStatus.PENDING)
            waiting.update(status=TranscriptStatus.FAILED, completion_reason="target_failed", completed_at=timezone.now())
            transcript = job.transcripts.first()
            if transcript is not None:
                JobStatusReconciler().reconcile(transcript)

    def has_active_work(self, target: Target) -> bool:
        from careerbench_runner.jobs.models import Transcript

        return Transcript.objects.filter(
            parent_job__target=target,
            status__in=[TranscriptStatus.PENDING, TranscriptStatus.IN_PROGRESS],
        ).exists()

    def request_teardown(self, target: Target, *, force: bool = False) -> Target:
        """Mark the target unusable now; the interface releases whatever it holds."""
        default = registry.default()
        if default is not None and target.name == (default.default_target() or {}).get("name"):
            raise ValueError("The default target cannot be torn down")
        if target.status == TargetStatus.TORN_DOWN:
            return target
        if not force and self.has_active_work(target):
            raise TargetBusy(f"Target {target.name} has pending or running transcripts")
        registry.get(target.interface).request_teardown(target, force=force)
        target.refresh_from_db()
        return target


def target_to_ref(target: Target) -> TargetRefSchema:
    return TargetRefSchema(target_id=target.uuid, name=target.name, interface=target.interface, url=target.url)


def target_to_schema(target: Target) -> TargetOutputSchema:
    details = registry.get(target.interface).describe(target) if target.interface in registry else None
    return TargetOutputSchema(
        target_id=target.uuid,
        name=target.name,
        interface=target.interface,
        url=target.url,
        status=target.status,
        job_scoped=target.job_scoped,
        details=details,
        created_at=target.created_at,
    )
