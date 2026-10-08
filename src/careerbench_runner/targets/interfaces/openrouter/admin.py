"""The OpenRouter advisor's panel on the Target admin page."""
from __future__ import annotations

from django.contrib import admin

from careerbench_runner.targets.interfaces.openrouter.models import OpenRouterAdvisor


class OpenRouterAdvisorInline(admin.StackedInline):
    model = OpenRouterAdvisor
    can_delete = False
    extra = 0
    max_num = 0
    verbose_name = "OpenRouter advisor"
    verbose_name_plural = "OpenRouter advisor"
    readonly_fields = ("model", "system_prompt", "temperature", "max_tokens", "created_at", "updated_at")
    fieldsets = (
        (None, {"fields": readonly_fields, "description": "Set at creation (POST /api/targets options); create a new target to change it."}),
    )
