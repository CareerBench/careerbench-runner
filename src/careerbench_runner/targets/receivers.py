"""Tear down a dataset's own target when the dataset settles.

Connected to ``jobs.signals.job_terminal`` in ``TargetsConfig.ready()``. The
sender uses ``send_robust``, so a failure here is logged without breaking the
job reconciler; the interface's own TTL reaper, if it has one, is the backstop.
"""
from __future__ import annotations

from careerbench_runner.targets.enums import TargetStatus


def tear_down_job_target(sender, *, job, **kwargs) -> None:
    """Partial runs included: resuming one starts a new target."""
    from careerbench_runner.targets.services import TargetService

    target = job.target
    if not target.job_scoped or target.status not in (TargetStatus.PROVISIONING, TargetStatus.READY):
        return
    TargetService().request_teardown(target)
