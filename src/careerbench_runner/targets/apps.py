from django.apps import AppConfig


class TargetsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "careerbench_runner.targets"

    def ready(self) -> None:
        from careerbench_runner.jobs.signals import job_terminal
        from careerbench_runner.targets import checks  # noqa: F401  (registers the plugin system checks)
        from careerbench_runner.targets.receivers import tear_down_job_target

        job_terminal.connect(tear_down_job_target, dispatch_uid="targets.tear_down_job_target")
