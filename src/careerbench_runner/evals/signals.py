"""Signals the evals app emits for other apps to build on.

``eval_run_terminal`` fires once when an eval run reaches completed, failed or
partial, with ``run=`` the EvalRun. Same contract as ``jobs.signals.job_terminal``:
receivers are quick, never raise, and are called with ``send_robust``.
"""
from __future__ import annotations

from django.dispatch import Signal

eval_run_terminal = Signal()
