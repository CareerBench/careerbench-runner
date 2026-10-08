from django.apps import AppConfig


class TargetsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "careerbench_runner.targets"

    def ready(self) -> None:
        from careerbench_runner.targets import checks  # noqa: F401  (registers the plugin system checks)
