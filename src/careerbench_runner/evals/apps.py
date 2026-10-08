from django.apps import AppConfig


class EvalsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "careerbench_runner.evals"
    verbose_name = "CareerBench Evals"

    def ready(self) -> None:
        from careerbench_runner.jobs.signals import job_terminal
        from careerbench_runner.evals.receivers import start_auto_eval

        job_terminal.connect(start_auto_eval, dispatch_uid="evals.auto_evaluate")
