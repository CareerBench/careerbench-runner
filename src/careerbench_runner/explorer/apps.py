"""Explorer app config."""
from __future__ import annotations

from django.apps import AppConfig


class ExplorerConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "careerbench_runner.explorer"
    verbose_name = "Synthetic Eval Explorer"
