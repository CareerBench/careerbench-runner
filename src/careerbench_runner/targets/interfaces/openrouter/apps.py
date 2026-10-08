from django.apps import AppConfig


class OpenRouterConfig(AppConfig):
    name = "careerbench_runner.targets.interfaces.openrouter"
    label = "openrouter"
    verbose_name = "Target interface: OpenRouter"

    def ready(self) -> None:
        from careerbench_runner.targets.interfaces.openrouter.interface import OpenRouterInterface
        from careerbench_runner.targets.registry import registry

        registry.register(OpenRouterInterface)
