"""Django admin for advisor targets.

The form explains itself from the registry: which interfaces this deployment
runs and what each is for, in the interface's own words (its docstring), so the
text cannot drift from the code. Interfaces that keep more than the row add
their own inline through ``TargetInterface.admin_inlines()``.
"""
from __future__ import annotations

from django import forms
from django.contrib import admin
from django.utils.html import escape, format_html, format_html_join
from django.utils.safestring import mark_safe

from careerbench_runner.core.admin import CompactAdminMixin, short_uuid
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.registry import registry


def interface_help() -> str:
    """One line per registered interface: key, label, description, queue, default."""
    rows = []
    for interface in registry.all():
        # Escaped pieces joined by hand: a docstring may contain braces, which
        # format_html would read as placeholders.
        notes = [escape(interface.description.rstrip("."))] if interface.description else []
        notes.append(format_html("conversations run on the <code>{}</code> queue", interface.queue))
        if interface.is_default:
            notes.append("the default: jobs without a target_id use its default target")
        rows.append((interface.key, interface.display_name, mark_safe(" ".join(f"{n}." for n in notes))))
    items = format_html_join("", "<li><code>{}</code> &mdash; {}: {}</li>", rows)
    return format_html(
        "<p>The <b>interface</b> is how CareerBench Runner talks to the target: a registered Django app under "
        "<code>targets/interfaces/</code> that opens one session per conversation. Registered in this deployment:</p>"
        "<ul>{}</ul>"
        "<p>Only these values are accepted, because dispatch, admission control and the conversation runner all look the "
        "interface up in the registry. A new value means installing a new interface app "
        "(<a href=\"/docs/architecture/target-contract/\">Writing a target interface</a>).</p>",
        items,
    )


TARGET_HELP = format_html(
    "<p>A <b>target</b> is an advisor CareerBench Runner can talk to. Every job points at one; <code>ready</code> is the only "
    "status a job accepts. A <b>static</b> target is an endpoint somebody else runs: name, interface, URL, done. "
    "An interface that starts its own runtimes records what it asked for and what came up "
    "in a panel of its own below the row.</p>"
    "<p>Targets are not added here: a row added in the admin skips the interface, so an Anthropic or OpenRouter "
    "target would have no model and a provisioned one would never be provisioned. Create targets on the "
    "Explorer's <a href=\"/targets/new/\">New target</a> page, with <code>POST /api/targets</code>, or through the "
    "bridge (<code>create_target</code>); the interface validates the options first.</p>"
)

STATUS_HELP = (
    "provisioning → ready | failed (the interface's panel has the error); torn_down after DELETE or the TTL reaper. "
    "Static targets are created ready."
)


@admin.register(Target)
class TargetAdmin(CompactAdminMixin, admin.ModelAdmin):
    change_list_template = "admin/targets/target/change_list.html"
    list_display = ("name", "short_id", "interface", "status", "url", "created_at")
    list_filter = ("interface", "status", "created_at")
    search_fields = ("name", "uuid", "url")
    ordering = ("name",)
    date_hierarchy = "created_at"
    readonly_fields = ("uuid", "created_at", "updated_at")

    def has_add_permission(self, request) -> bool:
        return False

    def get_fieldsets(self, request, obj=None):
        return (
            ("Target", {"fields": ("name", "interface", "url", "status"), "description": TARGET_HELP}),
            ("Record", {"fields": ("uuid", "created_at", "updated_at"), "classes": ("collapse",)}),
        )

    def get_inlines(self, request, obj=None):
        """The target's interface decides what else there is to see (a provisioned runtime, say)."""
        if obj is None or obj.interface not in registry:
            return ()
        return registry.get(obj.interface).admin_inlines()

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "interface":
            return forms.ChoiceField(choices=registry.choices(), label="Interface", help_text=interface_help())
        if db_field.name == "status":
            kwargs["help_text"] = STATUS_HELP
        if db_field.name == "url":
            kwargs["help_text"] = "Required for static targets (the advisor's endpoint). Filled in by the interface for provisioned ones."
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def changelist_view(self, request, extra_context=None):
        extra = {"target_help": TARGET_HELP, "interface_help": interface_help(), **(extra_context or {})}
        return super().changelist_view(request, extra_context=extra)

    @admin.display(description="UUID", ordering="uuid")
    def short_id(self, obj: Target) -> str:
        return short_uuid(obj.uuid)
