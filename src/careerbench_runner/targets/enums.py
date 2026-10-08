"""Target lifecycle states.

Which interfaces and provisioners exist is not an enum: ``targets.registry``
is the source of truth, populated by each interface app at startup.
"""
from __future__ import annotations

from django.db import models


class TargetStatus(models.TextChoices):
    """Lifecycle states of a target."""

    PROVISIONING = "provisioning", "Provisioning"
    READY = "ready", "Ready"
    FAILED = "failed", "Failed"
    TORN_DOWN = "torn_down", "Torn down"
