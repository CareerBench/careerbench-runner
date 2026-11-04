"""Explorer app config."""
from __future__ import annotations

from django.apps import AppConfig


class ExplorerConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "careerbench_runner.explorer"
    verbose_name = "Synthetic Eval Explorer"

    def ready(self) -> None:
        from django.contrib import admin

        # One sign-in page for the runner, the docs and /admin/, in the runner's style.
        admin.site.login_template = "explorer/login.html"
