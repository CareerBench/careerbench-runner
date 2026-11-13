"""Advisor targets: the system a synthetic job talks to."""
from __future__ import annotations

from django.db import models

from careerbench_runner.core.models import TimestampedModel, UUIDModel
from careerbench_runner.targets.enums import TargetStatus


class Target(UUIDModel, TimestampedModel):
    """An advisor endpoint CareerBench Runner can talk to.

    ``interface`` names the registered :class:`~targets.registry.TargetInterface`
    that knows how to hold a conversation with it. This row is all the core
    knows: a name, the interface, where it lives and whether it is ready. An
    interface that starts its own runtimes keeps what it asked for and what came
    up in its own model, one-to-one with this row.
    """

    name = models.CharField(max_length=255, unique=True)
    # Free-form on purpose: interfaces are plugins (targets.registry), validated
    # in TargetService against what is registered in this deployment.
    interface = models.CharField(max_length=32, db_index=True)
    url = models.URLField(max_length=500, blank=True, default="")
    status = models.CharField(
        max_length=32,
        choices=TargetStatus.choices,
        default=TargetStatus.READY,
        db_index=True,
    )
    job_scoped = models.BooleanField(
        default=False,
        help_text="Started for one dataset and torn down when it ends; hidden from target pickers.",
    )

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return f"{self.name} ({self.interface})"
