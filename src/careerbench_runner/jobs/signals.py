"""Signals the jobs app emits for other apps to build on.

``job_terminal`` fires once when a job reaches completed, failed or partial, with
``job=`` the SyntheticJob. Receivers run inside the reconciler's request or task,
so they must be quick and must not raise; the sender uses ``send_robust`` and logs
receiver errors without letting them break the job.
"""
from __future__ import annotations

from django.dispatch import Signal

job_terminal = Signal()
