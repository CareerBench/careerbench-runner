from django.apps import AppConfig


class EchoConfig(AppConfig):
    name = "careerbench_runner.targets.interfaces.echo"
    label = "echo"
    verbose_name = "Target interface: Echo (reference)"

    def ready(self) -> None:
        from careerbench_runner.targets.interfaces.echo.interface import EchoInterface
        from careerbench_runner.targets.registry import registry

        registry.register(EchoInterface)
