from __future__ import annotations

from django.contrib import admin
from django.db.models import Count, Q, QuerySet
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import path, reverse
from django.utils.html import format_html

from careerbench_runner.core.admin import CompactAdminMixin, parse_uuid, short_uuid
from careerbench_runner.conversation.prompts import PersonaPromptBuilder
from careerbench_runner.content.models import GoalDefinition, Persona


@admin.register(Persona)
class PersonaAdmin(CompactAdminMixin, admin.ModelAdmin):
    list_display = (
        "slug",
        "short_id",
        "geography",
        "transcript_count",
        "user_persona_excerpt",
        "created_at",
        "preview_link",
    )
    list_filter = ("geography", "created_at")
    search_fields = (
        "uuid",
        "user_persona",
        "slug",
        "geography",
        "content_id",
    )
    ordering = ("-created_at",)
    date_hierarchy = "created_at"
    readonly_fields = (
        "uuid",
        "created_at",
        "updated_at",
        "transcript_count_display",
        "content_id",
        "content_hash",
        "source_commit",
        "preview_link",
    )
    list_per_page = 50
    show_full_result_count = False

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "uuid",
                    "slug",
                    "geography",
                    "user_persona",
                    "transcript_count_display",
                    "preview_link",
                )
            },
        ),
        (
            "Content provenance",
            {
                "fields": ("content_id", "content_hash", "source_commit"),
            },
        ),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )

    @admin.display(description="UUID", ordering="uuid")
    def short_id(self, obj: Persona) -> str:
        return short_uuid(obj.uuid)

    @admin.display(description="Persona")
    def user_persona_excerpt(self, obj: Persona) -> str:
        text = obj.user_persona.replace("\n", " ")
        return text[:80] + ("…" if len(text) > 80 else "")

    @admin.display(description="Transcripts", ordering="transcript_count")
    def transcript_count(self, obj: Persona) -> str:
        count = getattr(obj, "transcript_count", obj.transcripts.count())
        url = reverse("admin:jobs_transcript_changelist") + f"?persona__id__exact={obj.pk}"
        return format_html('<a href="{}">{}</a>', url, count)

    @admin.display(description="Transcripts")
    def transcript_count_display(self, obj: Persona) -> str:
        return self.transcript_count(obj)

    @admin.display(description="Prompt")
    def preview_link(self, obj: Persona) -> str:
        if not obj.pk:
            return "—"
        url = reverse("admin:content_persona_preview_prompt", args=[obj.pk])
        return format_html('<a href="{}">Preview</a>', url)

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "<path:object_id>/preview-prompt/",
                self.admin_site.admin_view(self.preview_prompt_view),
                name="content_persona_preview_prompt",
            ),
        ]
        return custom + urls

    def preview_prompt_view(
        self, request: HttpRequest, object_id: str
    ) -> HttpResponse:
        persona = get_object_or_404(Persona, pk=object_id)
        goal_param = (request.GET.get("goal") or "").strip()
        goal: GoalDefinition | None = None
        if goal_param:
            uid = parse_uuid(goal_param)
            if uid:
                goal = GoalDefinition.objects.filter(
                    Q(content_id=uid) | Q(uuid=uid)
                ).first()
            if goal is None:
                goal = GoalDefinition.objects.filter(slug=goal_param).first()
        if goal is None:
            goal = GoalDefinition.objects.order_by("slug").first()

        goal_body = goal.body if goal else ""
        prompt = PersonaPromptBuilder().build_initial(
            persona.user_persona, goal_body=goal_body
        )
        note = ""
        if goal:
            note = f"Sample goal: {goal.slug} ({goal.content_id}). Pass ?goal=<slug|uuid> to change."
        else:
            note = "No goals loaded; using default completion criteria."

        return render(
            request,
            "admin/prompt_preview.html",
            {
                **self.admin_site.each_context(request),
                "title": f"Persona LLM prompt · {persona.slug or persona.uuid}",
                "opts": self.model._meta,
                "object": persona,
                "prompt": f"{note}\n\n{prompt}",
                "change_url": reverse("admin:content_persona_change", args=[persona.pk]),
            },
        )

    def get_queryset(self, request: HttpRequest) -> QuerySet[Persona]:
        return super().get_queryset(request).annotate(transcript_count=Count("transcripts"))

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet, search_term: str
    ) -> tuple[QuerySet, bool]:
        queryset, use_distinct = super().get_search_results(request, queryset, search_term)
        uid = parse_uuid(search_term)
        if uid:
            queryset |= self.model.objects.filter(Q(uuid=uid) | Q(content_id=uid))
        return queryset, use_distinct


@admin.register(GoalDefinition)
class GoalDefinitionAdmin(CompactAdminMixin, admin.ModelAdmin):
    list_display = ("slug", "name", "status", "updated_at")
    list_filter = ("status", "updated_at")
    search_fields = (
        "slug",
        "name",
        "description",
        "content_id",
        "external_refs",
        "content_hash",
        "source_commit",
        "uuid",
    )
    ordering = ("slug",)
    date_hierarchy = "updated_at"
    list_per_page = 50
    readonly_fields = (
        "uuid",
        "content_id",
        "content_hash",
        "source_commit",
        "created_at",
        "updated_at",
    )

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet, search_term: str
    ) -> tuple[QuerySet, bool]:
        queryset, use_distinct = super().get_search_results(
            request, queryset, search_term
        )
        uid = parse_uuid(search_term)
        if uid:
            queryset |= self.model.objects.filter(
                Q(uuid=uid) | Q(content_id=uid) | Q(external_refs__icontains=str(uid))
            )
            use_distinct = True
        return queryset, use_distinct
