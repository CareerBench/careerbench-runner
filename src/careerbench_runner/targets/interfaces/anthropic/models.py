"""The advisor configuration behind an ``anthropic`` target."""
from __future__ import annotations

from django.db import models

from careerbench_runner.core.models import TimestampedModel
from careerbench_runner.targets.interfaces.openrouter.prompts import DEFAULT_SYSTEM_PROMPT
from careerbench_runner.targets.models import Target

DEFAULT_MAX_TOKENS = 1024


class AdvisorEffort(models.TextChoices):
    NONE = "none", "none: no thinking, cheapest"
    LOW = "low", "low: brief thinking"
    MEDIUM = "medium", "medium: more thinking, more output tokens"
    HIGH = "high", "high: the most thinking, the most output tokens"


class AnthropicAdvisor(TimestampedModel):
    """The model, prompt and effort an ``anthropic`` target answers with.

    One row per target, written once at creation: a target is one advisor
    configuration, so runs against it are comparable. ``system_prompt`` always
    holds the full text, the shipped default included.
    """

    target = models.OneToOneField(Target, on_delete=models.CASCADE, related_name="anthropic_advisor", primary_key=True)
    model = models.CharField(max_length=255, help_text="Anthropic model id, e.g. claude-sonnet-4-6.")
    system_prompt = models.TextField(default=DEFAULT_SYSTEM_PROMPT)
    max_tokens = models.PositiveIntegerField(
        default=DEFAULT_MAX_TOKENS, help_text="Ceiling on each advisor reply (thinking has its own allowance)."
    )
    effort = models.CharField(
        max_length=8, choices=AdvisorEffort.choices, help_text="Thinking effort; none turns thinking off."
    )

    class Meta:
        verbose_name = "Anthropic advisor"

    def __str__(self) -> str:
        return f"{self.target_id} on {self.model}"

    def to_dict(self) -> dict:
        return {
            "model": self.model,
            "system_prompt": self.system_prompt,
            "max_tokens": self.max_tokens,
            "effort": self.effort,
        }
