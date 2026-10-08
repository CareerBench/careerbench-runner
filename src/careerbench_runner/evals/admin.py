"""Django admin for eval fixtures and runs."""
from __future__ import annotations

from django.contrib import admin
from django.db.models import Q, QuerySet
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import path, reverse
from django.utils.html import format_html

from careerbench_runner.core.admin import CompactAdminMixin, parse_uuid, short_uuid
from careerbench_runner.content.models import EvalDefinition
from careerbench_runner.evals.transcript import inject_transcript

SAMPLE_TRANSCRIPT = (
    "## Conversation for evaluation\n\n"
    "**Scoring scope:** Judge only messages labeled **Advisor** below.\n\n"
    "## Transcript\n\n"
    "**Learner (context only):** Hi, I'm exploring a career change into product.\n\n"
    "**Advisor:** Thanks for sharing. What draws you to product work?\n\n"
    "**Learner (context only):** I like solving user problems and collaborating.\n\n"
    "**Advisor:** Let's map your transferable skills to PM competencies."
)


@admin.register(EvalDefinition)
class EvalDefinitionAdmin(CompactAdminMixin, admin.ModelAdmin):
    list_display = ("slug", "name", "status", "updated_at", "preview_links")
    list_filter = ("status", "updated_at")
    search_fields = (
        "slug",
        "name",
        "description",
        "content_id",
        "content_hash",
        "source_commit",
        "uuid",
    )
    ordering = ("slug",)
    date_hierarchy = "updated_at"
    list_per_page = 50
    show_full_result_count = False
    readonly_fields = (
        "preview_links",
        "uuid",
        "content_id",
        "content_hash",
        "source_commit",
        "created_at",
        "updated_at",
    )

    fieldsets = (
        (None, {"fields": ("slug", "name", "status", "description", "preview_links")}),
        (
            "Prompt bodies",
            {"fields": ("applicability_body", "judge_body")},
        ),
        (
            "Provenance",
            {"fields": ("uuid", "content_id", "content_hash", "source_commit")},
        ),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )

    @admin.display(description="Preview")
    def preview_links(self, obj: EvalDefinition) -> str:
        if not obj.pk:
            return "—"
        app_url = reverse(
            "admin:evals_evaldefinition_preview_applicability", args=[obj.pk]
        )
        judge_url = reverse(
            "admin:evals_evaldefinition_preview_judge", args=[obj.pk]
        )
        return format_html(
            '<a href="{}">Applicability</a> · <a href="{}">Judge</a>',
            app_url,
            judge_url,
        )

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "<path:object_id>/preview-applicability/",
                self.admin_site.admin_view(self.preview_applicability_view),
                name="evals_evaldefinition_preview_applicability",
            ),
            path(
                "<path:object_id>/preview-judge/",
                self.admin_site.admin_view(self.preview_judge_view),
                name="evals_evaldefinition_preview_judge",
            ),
        ]
        return custom + urls

    def preview_applicability_view(
        self, request: HttpRequest, object_id: str
    ) -> HttpResponse:
        obj = get_object_or_404(EvalDefinition, pk=object_id)
        prompt = inject_transcript(obj.applicability_body or "", SAMPLE_TRANSCRIPT)
        return render(
            request,
            "admin/prompt_preview.html",
            {
                **self.admin_site.each_context(request),
                "title": f"Applicability prompt · {obj.slug}",
                "opts": self.model._meta,
                "object": obj,
                "prompt": prompt,
                "change_url": reverse(
                    "admin:evals_evaldefinition_change", args=[obj.pk]
                ),
            },
        )

    def preview_judge_view(self, request: HttpRequest, object_id: str) -> HttpResponse:
        obj = get_object_or_404(EvalDefinition, pk=object_id)
        prompt = inject_transcript(obj.judge_body or "", SAMPLE_TRANSCRIPT)
        return render(
            request,
            "admin/prompt_preview.html",
            {
                **self.admin_site.each_context(request),
                "title": f"Judge prompt · {obj.slug}",
                "opts": self.model._meta,
                "object": obj,
                "prompt": prompt,
                "change_url": reverse(
                    "admin:evals_evaldefinition_change", args=[obj.pk]
                ),
            },
        )

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet, search_term: str
    ) -> tuple[QuerySet, bool]:
        queryset, use_distinct = super().get_search_results(
            request, queryset, search_term
        )
        uid = parse_uuid(search_term)
        if uid:
            queryset |= self.model.objects.filter(Q(uuid=uid) | Q(content_id=uid))
            use_distinct = True
        return queryset, use_distinct
