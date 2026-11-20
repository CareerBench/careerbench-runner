"""Django admin for jobs, transcripts, and conversation browsing."""
from __future__ import annotations

import json

from django.contrib import admin
from django.db.models import Count, Q, QuerySet
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils.html import format_html

from careerbench_runner.core.admin import CompactAdminMixin, parse_uuid, short_uuid
from careerbench_runner.jobs.models import (
    EvalResult,
    EvalRun,
    JudgeBatch,
    Message,
    SyntheticJob,
    Transcript,
    TranscriptEvent,
    TranscriptMetadata,
)


class MessageInline(admin.TabularInline):
    model = Message
    extra = 0
    can_delete = False
    fields = ("sequence_number", "type", "is_error", "text_content", "uuid")
    readonly_fields = fields
    ordering = ("sequence_number",)
    show_change_link = False

    def has_add_permission(self, request: HttpRequest, obj: Transcript | None = None) -> bool:
        return False


def _payload_excerpt(payload: dict) -> str:
    text = json.dumps(payload, ensure_ascii=False) if payload else ""
    return text[:100] + ("…" if len(text) > 100 else "")


class TranscriptEventInline(admin.TabularInline):
    """Tool calls, tool results, thinking and system events of the advisor turns."""

    model = TranscriptEvent
    extra = 0
    can_delete = False
    fields = ("sequence_number", "kind", "name", "is_error", "payload_excerpt", "message_uuid")
    readonly_fields = fields
    ordering = ("sequence_number",)
    show_change_link = False

    def has_add_permission(self, request: HttpRequest, obj: Transcript | None = None) -> bool:
        return False

    @admin.display(description="Payload")
    def payload_excerpt(self, obj: TranscriptEvent) -> str:
        return _payload_excerpt(obj.payload)


@admin.register(SyntheticJob)
class SyntheticJobAdmin(CompactAdminMixin, admin.ModelAdmin):
    list_display = (
        "name",
        "short_id",
        "status",
        "target",
        "transcript_count",
        "created_at",
        "completed_at",
    )
    list_filter = ("status", "target__interface", "created_at", "completed_at")
    list_select_related = ("target",)
    search_fields = ("uuid", "name", "target__name")
    ordering = ("-created_at",)
    date_hierarchy = "created_at"
    readonly_fields = (
        "uuid",
        "created_at",
        "updated_at",
        "completed_at",
        "target",
        "target_options",
        "transcript_count",
        "transcripts_link",
    )
    # Large jobs can have hundreds of transcripts; browse via filtered changelist.
    inlines: list = []
    list_per_page = 50
    show_full_result_count = False
    fields = (
        "name",
        "status",
        "auto_evaluate",
        "eval_spec",
        "uuid",
        "target",
        "target_options",
        "transcript_count",
        "transcripts_link",
        "created_at",
        "updated_at",
        "completed_at",
    )

    def has_add_permission(self, request: HttpRequest) -> bool:
        # A job added here would have no transcripts and nothing dispatched; start jobs from
        # the Explorer's New job page or POST /api/generate-synthetic-data.
        return False

    @admin.display(description="UUID", ordering="uuid")
    def short_id(self, obj: SyntheticJob) -> str:
        return short_uuid(obj.uuid)

    @admin.display(description="Transcripts", ordering="transcript_count")
    def transcript_count(self, obj: SyntheticJob) -> int:
        return getattr(obj, "transcript_count", obj.transcripts.count())

    @admin.display(description="Browse transcripts")
    def transcripts_link(self, obj: SyntheticJob) -> str:
        if not obj.pk:
            return "—"
        url = (
            reverse("admin:jobs_transcript_changelist")
            + f"?parent_job__id__exact={obj.pk}"
        )
        count = getattr(obj, "transcript_count", None)
        label = (
            f"Open {count} transcripts" if count is not None else "Open transcripts"
        )
        return format_html('<a class="button" href="{}">{}</a>', url, label)

    def get_queryset(self, request: HttpRequest) -> QuerySet[SyntheticJob]:
        return super().get_queryset(request).annotate(transcript_count=Count("transcripts"))

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet, search_term: str
    ) -> tuple[QuerySet, bool]:
        queryset, use_distinct = super().get_search_results(request, queryset, search_term)
        uid = parse_uuid(search_term)
        if uid:
            queryset |= self.model.objects.filter(Q(uuid=uid))
        return queryset, use_distinct


@admin.register(Transcript)
class TranscriptAdmin(CompactAdminMixin, admin.ModelAdmin):
    list_display = (
        "short_id",
        "status",
        "parent_job_link",
        "persona_link",
        "message_count",
        "completion_reason",
        "total_cost",
        "created_at",
        "transcript_link",
    )
    list_filter = ("status", "created_at", "completed_at", "completion_reason")
    search_fields = (
        "uuid",
        "session_ref",
        "completion_reason",
        "parent_job__uuid",
        "parent_job__name",
        "persona__uuid",
        "persona__slug",
        "persona__geography",
    )
    ordering = ("-created_at",)
    date_hierarchy = "created_at"
    list_select_related = ("parent_job", "persona")
    autocomplete_fields = ("parent_job", "persona")
    readonly_fields = (
        "uuid",
        "created_at",
        "updated_at",
        "completed_at",
        "celery_task_id",
        "prompt_tokens",
        "completion_tokens",
        "cached_tokens",
        "total_cost",
        "persona_prompt_tokens",
        "persona_completion_tokens",
        "persona_cached_tokens",
        "persona_reasoning_tokens",
        "persona_total_cost",
        "cache_write_tokens",
        "avg_ttft_ms",
        "message_count",
        "transcript_link",
    )
    # Extension apps add theirs with core.admin.add_inlines.
    inlines = [MessageInline, TranscriptEventInline]
    list_per_page = 50
    show_full_result_count = False

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "uuid",
                    "parent_job",
                    "persona",
                    "status",
                    "completion_reason",
                    "transcript_link",
                )
            },
        ),
        (
            "Goal / provenance",
            {
                "classes": ("collapse",),
                "fields": ("goal", "goal_tree", "persona_tree"),
            },
        ),
        (
            "Session / metrics",
            {
                "fields": (
                    "session_ref",
                    "message_count",
                    "prompt_tokens",
                    "completion_tokens",
                    "cached_tokens",
                    "total_cost",
                    "persona_prompt_tokens",
                    "persona_completion_tokens",
                    "persona_cached_tokens",
                    "persona_reasoning_tokens",
                    "persona_total_cost",
                    "cache_write_tokens",
                    "avg_ttft_ms",
                    "celery_task_id",
                    "created_at",
                    "updated_at",
                    "completed_at",
                )
            },
        ),
    )

    @admin.display(description="UUID", ordering="uuid")
    def short_id(self, obj: Transcript) -> str:
        return short_uuid(obj.uuid)

    @admin.display(description="Job", ordering="parent_job__name")
    def parent_job_link(self, obj: Transcript) -> str:
        url = reverse("admin:jobs_syntheticjob_change", args=[obj.parent_job_id])
        return format_html('<a href="{}">{}</a>', url, obj.parent_job.name)

    @admin.display(description="Persona", ordering="persona__slug")
    def persona_link(self, obj: Transcript) -> str:
        url = reverse("admin:content_persona_change", args=[obj.persona_id])
        label = obj.persona.slug or obj.persona.uuid
        return format_html('<a href="{}">{}</a>', url, label)

    @admin.display(description="Transcript")
    def transcript_link(self, obj: Transcript) -> str:
        if not obj.pk:
            return "—"
        url = reverse("admin:jobs_transcript_view", args=[obj.pk])
        return format_html('<a class="button" href="{}">Browse</a>', url)

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "browse/",
                self.admin_site.admin_view(self.browse_view),
                name="jobs_transcript_browse",
            ),
            path(
                "<path:object_id>/transcript/",
                self.admin_site.admin_view(self.transcript_view),
                name="jobs_transcript_view",
            ),
        ]
        return custom + urls

    def changelist_view(self, request: HttpRequest, extra_context: dict | None = None):
        extra_context = extra_context or {}
        extra_context["browse_url"] = reverse("admin:jobs_transcript_browse")
        return super().changelist_view(request, extra_context=extra_context)

    def browse_view(self, request: HttpRequest) -> HttpResponse:
        """Searchable conversation browser (list + transcript pane)."""
        q = (request.GET.get("q") or "").strip()
        status = (request.GET.get("status") or "").strip()
        selected_raw = (request.GET.get("chat") or "").strip()

        qs = Transcript.objects.select_related("persona", "parent_job").order_by("-created_at")
        if status:
            qs = qs.filter(status=status)
        if q:
            uid = parse_uuid(q)
            if uid:
                qs = qs.filter(
                    Q(uuid=uid)
                    | Q(parent_job__uuid=uid)
                    | Q(persona__uuid=uid)
                    | Q(session_ref__icontains=str(uid))
                )
            else:
                qs = qs.filter(
                    Q(parent_job__name__icontains=q)
                    | Q(session_ref__icontains=q)
                    | Q(persona__slug__icontains=q)
                    | Q(persona__user_persona__icontains=q)
                    | Q(persona__geography__icontains=q)
                    | Q(completion_reason__icontains=q)
                    | Q(messages__text_content__icontains=q)
                ).distinct()

        transcripts = list(qs[:100])
        selected: Transcript | None = None
        messages: list[Message] = []

        if selected_raw:
            uid = parse_uuid(selected_raw)
            selected = next(
                (
                    c
                    for c in transcripts
                    if str(c.pk) == selected_raw or (uid and c.uuid == uid)
                ),
                None,
            )
            if selected is None:
                lookup = Q(uuid=uid) if uid else Q(pk=selected_raw)
                selected = get_object_or_404(
                    Transcript.objects.select_related("persona", "parent_job"),
                    lookup,
                )
        elif transcripts:
            selected = transcripts[0]

        if selected:
            messages = list(selected.messages.order_by("sequence_number"))

        context = {
            **self.admin_site.each_context(request),
            "title": "Browse conversations",
            "opts": self.model._meta,
            "transcripts": transcripts,
            "selected": selected,
            "messages": messages,
            "q": q,
            "status": status,
            "status_choices": Transcript._meta.get_field("status").choices,
            "changelist_url": reverse("admin:jobs_transcript_changelist"),
        }
        return render(request, "admin/jobs/transcript/browse.html", context)

    def transcript_view(self, request: HttpRequest, object_id: str) -> HttpResponse:
        """Single-conversation transcript page."""
        chat = get_object_or_404(
            Transcript.objects.select_related("persona", "parent_job"),
            pk=object_id,
        )
        messages = list(chat.messages.order_by("sequence_number"))
        context = {
            **self.admin_site.each_context(request),
            "title": f"Transcript · {chat.uuid}",
            "opts": self.model._meta,
            "chat": chat,
            "messages": messages,
            "changelist_url": reverse("admin:jobs_transcript_changelist"),
            "browse_url": reverse("admin:jobs_transcript_browse") + f"?chat={chat.pk}",
            "change_url": reverse("admin:jobs_transcript_change", args=[chat.pk]),
        }
        return render(request, "admin/jobs/transcript/detail.html", context)

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet, search_term: str
    ) -> tuple[QuerySet, bool]:
        queryset, use_distinct = super().get_search_results(request, queryset, search_term)
        uid = parse_uuid(search_term)
        if uid:
            queryset |= self.model.objects.filter(
                Q(uuid=uid)
                | Q(session_ref__icontains=str(uid))
                | Q(parent_job__uuid=uid)
                | Q(persona__uuid=uid)
            )
            use_distinct = True
        return queryset, use_distinct

    def response_change(self, request: HttpRequest, obj: Transcript) -> HttpResponse:
        if "_view_transcript" in request.POST:
            return redirect("admin:jobs_transcript_view", object_id=obj.pk)
        return super().response_change(request, obj)


@admin.register(Message)
class MessageAdmin(CompactAdminMixin, admin.ModelAdmin):
    list_display = (
        "short_id",
        "transcript",
        "type",
        "is_error",
        "sequence_number",
        "excerpt",
        "created_at",
    )
    list_filter = ("type", "is_error", "created_at")
    search_fields = (
        "uuid",
        "transcript__uuid",
        "transcript__session_ref",
        "transcript__persona__slug",
        "transcript__parent_job__name",
    )
    ordering = ("transcript", "sequence_number")
    list_select_related = ("transcript", "transcript__persona", "transcript__parent_job")
    autocomplete_fields = ("transcript",)
    readonly_fields = ("uuid", "created_at", "updated_at")
    list_per_page = 100
    show_full_result_count = False

    @admin.display(description="UUID", ordering="uuid")
    def short_id(self, obj: Message) -> str:
        return short_uuid(obj.uuid)

    @admin.display(description="Text")
    def excerpt(self, obj: Message) -> str:
        text = (obj.text_content or "").replace("\n", " ")
        return text[:100] + ("…" if len(text) > 100 else "")


@admin.register(TranscriptEvent)
class TranscriptEventAdmin(CompactAdminMixin, admin.ModelAdmin):
    list_display = (
        "transcript",
        "sequence_number",
        "kind",
        "name",
        "is_error",
        "excerpt",
        "created_at",
    )
    list_filter = ("kind", "is_error", "created_at")
    search_fields = (
        "name",
        "message_uuid",
        "transcript__uuid",
        "transcript__persona__slug",
        "transcript__parent_job__name",
    )
    ordering = ("transcript", "sequence_number")
    list_select_related = ("transcript", "transcript__persona", "transcript__parent_job")
    autocomplete_fields = ("transcript",)
    readonly_fields = ("created_at", "updated_at")
    list_per_page = 100
    show_full_result_count = False

    @admin.display(description="Payload")
    def excerpt(self, obj: TranscriptEvent) -> str:
        return _payload_excerpt(obj.payload)


@admin.register(TranscriptMetadata)
class TranscriptMetadataAdmin(CompactAdminMixin, admin.ModelAdmin):
    list_display = ("transcript", "message_uuid", "ttft_ms", "total_duration_ms", "content_chunks")
    list_filter = ("created_at",)
    search_fields = ("transcript__uuid", "message_uuid")
    ordering = ("-created_at",)
    list_select_related = ("transcript",)
    autocomplete_fields = ("transcript",)
    readonly_fields = ("created_at", "updated_at")


class JudgeBatchInline(admin.TabularInline):
    """The provider batches of a batch-mode run: one per provider, model, stage and attempt."""

    model = JudgeBatch
    extra = 0
    can_delete = False
    fields = ("stage", "provider", "model", "attempt", "status", "provider_batch_id", "requests_total", "requests_succeeded", "requests_errored", "requests_expired", "requests_canceled", "submitted_at", "ended_at", "error")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None) -> bool:
        return False


@admin.register(EvalRun)
class EvalRunAdmin(CompactAdminMixin, admin.ModelAdmin):
    list_display = (
        "name",
        "short_id",
        "status",
        "judge_mode",
        "job_link",
        "result_count",
        "judges_display",
        "applicability_model_short",
        "created_at",
        "completed_at",
    )
    list_filter = ("status", "judge_mode", "created_at", "completed_at")
    search_fields = (
        "name",
        "uuid",
        "commit_hash",
        "applicability_model",
        "synthetic_job__name",
        "synthetic_job__uuid",
        "batches__provider_batch_id",
    )
    ordering = ("-created_at",)
    date_hierarchy = "created_at"
    list_select_related = ("synthetic_job",)
    autocomplete_fields = ("synthetic_job",)
    # Do not inline EvalResult rows — a single run can have tens of thousands. The
    # batches are few (one per provider, model, stage and attempt).
    inlines = [JudgeBatchInline]
    list_per_page = 50
    show_full_result_count = False
    readonly_fields = (
        "uuid",
        "created_at",
        "updated_at",
        "completed_at",
        "commit_hash",
        "applicability_model",
        "judges",
        "judge_mode",
        "result_count",
        "results_link",
    )

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "name",
                    "uuid",
                    "status",
                    "synthetic_job",
                    "result_count",
                    "results_link",
                )
            },
        ),
        (
            "Judge / applicability",
            {"fields": ("applicability_model", "judges", "commit_hash")},
        ),
        (
            "Timestamps",
            {"fields": ("created_at", "updated_at", "completed_at")},
        ),
    )

    @admin.display(description="UUID", ordering="uuid")
    def short_id(self, obj: EvalRun) -> str:
        return short_uuid(obj.uuid)

    @admin.display(description="Synthetic job", ordering="synthetic_job__name")
    def job_link(self, obj: EvalRun) -> str:
        job = obj.synthetic_job
        url = reverse("admin:jobs_syntheticjob_change", args=[job.pk])
        return format_html('<a href="{}">{}</a>', url, job.name)

    @admin.display(description="Results", ordering="result_count")
    def result_count(self, obj: EvalRun) -> int:
        return getattr(obj, "result_count", obj.results.count())

    @admin.display(description="Browse results")
    def results_link(self, obj: EvalRun) -> str:
        if not obj.pk:
            return "—"
        url = (
            reverse("admin:jobs_evalresult_changelist")
            + f"?eval_run__id__exact={obj.pk}"
        )
        count = getattr(obj, "result_count", None)
        label = f"Open {count} results" if count is not None else "Open results"
        return format_html('<a class="button" href="{}">{}</a>', url, label)

    @admin.display(description="Judges")
    def judges_display(self, obj: EvalRun) -> str:
        judges = obj.judges or []
        if not judges:
            return "—"
        parts = [
            f"{j.get('provider', '?')}/{j.get('model_identifier', '?')}"
            for j in judges
        ]
        text = ", ".join(parts)
        return text[:60] + ("…" if len(text) > 60 else "")

    @admin.display(description="Applicability", ordering="applicability_model")
    def applicability_model_short(self, obj: EvalRun) -> str:
        text = obj.applicability_model or "—"
        return text[:40] + ("…" if len(text) > 40 else "")

    def get_queryset(self, request: HttpRequest) -> QuerySet[EvalRun]:
        return super().get_queryset(request).annotate(result_count=Count("results"))

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet, search_term: str
    ) -> tuple[QuerySet, bool]:
        queryset, use_distinct = super().get_search_results(
            request, queryset, search_term
        )
        uid = parse_uuid(search_term)
        if uid:
            # Keep UUID lookup on the run / job only — joining results is expensive.
            queryset |= self.model.objects.filter(
                Q(uuid=uid) | Q(synthetic_job__uuid=uid)
            )
        return queryset, use_distinct


@admin.register(EvalResult)
class EvalResultAdmin(CompactAdminMixin, admin.ModelAdmin):
    list_display = (
        "short_id",
        "eval_run_link",
        "eval_definition",
        "judge_provider",
        "judge_model",
        "applicable",
        "passed",
        "error",
        "status",
        "transcript_link",
        "created_at",
    )
    list_filter = (
        "status",
        "applicable",
        "passed",
        "error",
        "judge_provider",
        ("eval_definition", admin.RelatedOnlyFieldListFilter),
        ("eval_run", admin.RelatedOnlyFieldListFilter),
        "created_at",
    )
    search_fields = (
        "uuid",
        "eval_run__name",
        "eval_run__uuid",
        "eval_definition__slug",
        "eval_definition__name",
        "judge_provider",
        "judge_model",
        "eval_tree",
        "completion_reason",
        "celery_task_id",
        "transcript__uuid",
        "transcript__session_ref",
        "transcript__persona__slug",
    )
    ordering = ("-created_at",)
    date_hierarchy = "created_at"
    list_select_related = (
        "eval_run",
        "eval_run__synthetic_job",
        "eval_definition",
        "transcript",
        "transcript__persona",
    )
    autocomplete_fields = ("eval_run", "transcript", "eval_definition")
    list_per_page = 50
    show_full_result_count = False
    readonly_fields = (
        "uuid",
        "created_at",
        "updated_at",
        "completed_at",
        "celery_task_id",
        "eval_tree",
        "applicability_prompt_tokens",
        "applicability_cached_tokens",
        "applicability_completion_tokens",
        "applicability_reasoning_tokens",
        "judge_prompt_tokens",
        "judge_cached_tokens",
        "judge_completion_tokens",
        "judge_reasoning_tokens",
        "cache_write_tokens",
        "applicability_cost",
        "total_cost",
        "transcript_link",
    )

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "uuid",
                    "eval_run",
                    "transcript",
                    "transcript_link",
                    "eval_definition",
                    "eval_tree",
                    "status",
                    "completion_reason",
                    "celery_task_id",
                )
            },
        ),
        (
            "Applicability",
            {
                "fields": (
                    "applicable",
                    "applicability_reasoning",
                    "applicability_prompt_tokens",
                    "applicability_cached_tokens",
                    "applicability_completion_tokens",
                    "applicability_reasoning_tokens",
                    "applicability_cost",
                )
            },
        ),
        (
            "Judgment",
            {
                "fields": (
                    "judge_provider",
                    "judge_model",
                    "passed",
                    "error",
                    "reasoning",
                    "judge_prompt_tokens",
                    "judge_cached_tokens",
                    "judge_completion_tokens",
                    "judge_reasoning_tokens",
                )
            },
        ),
        (
            "Metrics",
            {
                "classes": ("collapse",),
                "fields": ("total_cost", "cache_write_tokens"),
            },
        ),
        (
            "Timestamps",
            {"fields": ("created_at", "updated_at", "completed_at")},
        ),
    )

    @admin.display(description="UUID", ordering="uuid")
    def short_id(self, obj: EvalResult) -> str:
        return short_uuid(obj.uuid)

    @admin.display(description="Eval run", ordering="eval_run__name")
    def eval_run_link(self, obj: EvalResult) -> str:
        url = reverse("admin:jobs_evalrun_change", args=[obj.eval_run_id])
        return format_html('<a href="{}">{}</a>', url, obj.eval_run.name)

    @admin.display(description="Transcript")
    def transcript_link(self, obj: EvalResult) -> str:
        if not obj.pk or not obj.transcript_id:
            return "—"
        url = reverse("admin:jobs_transcript_view", args=[obj.transcript_id])
        label = short_uuid(obj.transcript.uuid)
        return format_html('<a href="{}">{}</a>', url, label)

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet, search_term: str
    ) -> tuple[QuerySet, bool]:
        queryset, use_distinct = super().get_search_results(
            request, queryset, search_term
        )
        uid = parse_uuid(search_term)
        if uid:
            queryset |= self.model.objects.filter(
                Q(uuid=uid)
                | Q(eval_run__uuid=uid)
                | Q(transcript__uuid=uid)
                | Q(eval_definition__uuid=uid)
                | Q(eval_definition__content_id=uid)
            )
            use_distinct = True
        return queryset, use_distinct
