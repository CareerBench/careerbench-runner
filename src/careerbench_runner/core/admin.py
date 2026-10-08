"""Small helpers shared by admin modules."""
from __future__ import annotations

import uuid

from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from rest_framework_api_key.admin import APIKeyModelAdmin

from careerbench_runner.core.models import ReadOnlyAPIKey, User


def parse_uuid(term: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(term.strip())
    except (ValueError, AttributeError, TypeError):
        return None


def short_uuid(value: uuid.UUID | str | None, length: int = 8) -> str:
    """Compact uuid fragment for admin list/str displays."""
    if value is None:
        return "—"
    text = str(value)
    return text[:length] if len(text) >= length else text


def get_search_help_text(search_fields: list[str]) -> str:
    """Human-readable description of ModelAdmin.search_fields for the search box."""

    def get_single_search_field_text(search_field: str) -> str:
        search_field_text = (
            search_field.replace("__", "_")
            .replace("_", " ")
            .title()
            .replace("Uuid", "UUID")
        )
        return search_field_text

    help_parts = map(get_single_search_field_text, search_fields)
    return "Searchable fields are: " + " | ".join(help_parts)


class CompactAdminMixin:
    """Shared admin CSS so wide uuid/FK cells don't collapse the filter sidebar.

    Also wires ``search_help_text`` from ``search_fields`` when present.
    """

    class Media:
        css = {"all": ("admin/css/compact_changelist.css",)}

    def __init__(self, model, admin_site) -> None:
        super().__init__(model, admin_site)
        fields = getattr(self, "search_fields", None)
        if fields:
            self.search_help_text = get_search_help_text(list(fields))


@admin.register(ReadOnlyAPIKey)
class ReadOnlyAPIKeyAdmin(APIKeyModelAdmin):
    pass


@admin.register(User)
class CareerBenchUserAdmin(UserAdmin):
    """Django's user admin, rearranged for an email login without a username."""

    ordering = ("email",)
    list_display = ("email", "first_name", "last_name", "is_staff", "is_active", "last_login")
    list_filter = ("is_staff", "is_superuser", "is_active", "groups")
    search_fields = ("email", "first_name", "last_name")
    search_help_text = get_search_help_text(list(search_fields))
    fieldsets = (
        (None, {"fields": ("email", "password")}),
        ("Personal info", {"fields": ("first_name", "last_name")}),
        ("Permissions", {"fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions")}),
        ("Important dates", {"fields": ("last_login", "date_joined")}),
    )
    add_fieldsets = ((None, {"classes": ("wide",), "fields": ("email", "password1", "password2")}),)


def add_inlines(model, *inlines: type[admin.options.InlineModelAdmin], first: bool = False) -> None:
    """Attach inlines to another app's registered ModelAdmin.

    The way an extension app hangs its rows off a core model's admin page without
    the core importing it (a checks app adds its rows to the transcript page).
    Call it from ``AppConfig.ready()``; the core's admin modules are registered by
    then (``django.contrib.admin`` autodiscovers first).
    """
    model_admin = admin.site.get_model_admin(model)
    current = [i for i in model_admin.inlines if i not in inlines]
    model_admin.inlines = [*inlines, *current] if first else [*current, *inlines]
