"""The Anthropic advisor's panel on the Target admin page."""
from __future__ import annotations

from django.contrib import admin

from careerbench_runner.targets.interfaces.anthropic.models import AnthropicAdvisor


class AnthropicAdvisorInline(admin.StackedInline):
    model = AnthropicAdvisor
    can_delete = False
    extra = 0
    max_num = 0
    verbose_name = "Anthropic advisor"
    verbose_name_plural = "Anthropic advisor"
    readonly_fields = ("model", "system_prompt", "max_tokens", "effort", "created_at", "updated_at")
    fieldsets = (
        (None, {"fields": readonly_fields, "description": "Set at creation; create a new target to change it."}),
    )
