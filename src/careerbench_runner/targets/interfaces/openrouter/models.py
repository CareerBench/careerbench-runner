"""The advisor configuration behind an ``openrouter`` target."""
from __future__ import annotations

from django.db import models

from careerbench_runner.core.models import TimestampedModel
from careerbench_runner.targets.interfaces.openrouter.prompts import DEFAULT_SYSTEM_PROMPT
from careerbench_runner.targets.models import Target


class OpenRouterAdvisor(TimestampedModel):
    """The model and prompt an ``openrouter`` target answers with.

    One row per target, written once at creation: a target is one advisor
    configuration, so runs against it are comparable. ``system_prompt`` always
    holds the full text, the shipped default included.
    """

    target = models.OneToOneField(Target, on_delete=models.CASCADE, related_name="openrouter", primary_key=True)
    model = models.CharField(max_length=255, help_text="OpenRouter model id, e.g. anthropic/claude-sonnet-5.")
    system_prompt = models.TextField(default=DEFAULT_SYSTEM_PROMPT)
    temperature = models.FloatField(null=True, blank=True, help_text="Empty: the provider's default.")
    max_tokens = models.PositiveIntegerField(null=True, blank=True, help_text="Empty: the provider's default.")

    class Meta:
        verbose_name = "OpenRouter advisor"

    def __str__(self) -> str:
        return f"{self.target_id} on {self.model}"

    def to_dict(self) -> dict:
        return {
            "model": self.model,
            "system_prompt": self.system_prompt,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
