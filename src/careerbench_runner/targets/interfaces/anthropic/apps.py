from django.apps import AppConfig


class AnthropicAdvisorConfig(AppConfig):
    name = "careerbench_runner.targets.interfaces.anthropic"
    # Not "anthropic": the label names the app's tables and must not read like the SDK package.
    label = "anthropic_advisor"
    verbose_name = "Target interface: Anthropic"

    def ready(self) -> None:
        from careerbench_runner.targets.interfaces.anthropic.interface import AnthropicInterface
        from careerbench_runner.targets.registry import registry

        registry.register(AnthropicInterface)
