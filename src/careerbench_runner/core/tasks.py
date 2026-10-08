"""Celery task module of the core app (autodiscovered as ``core.tasks``)."""
from careerbench_runner.core.metrics import publish_metrics  # noqa: F401  re-export for autodiscovery
