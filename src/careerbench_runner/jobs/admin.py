"""Django admin for jobs, transcripts, and conversation browsing."""
from __future__ import annotations

import json

from django.contrib import admin
from django.db.models import Count, Q, QuerySet, Sum
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils.html import format_html

from careerbench_runner.core.admin import CompactAdminMixin, parse_uuid, short_uuid
from careerbench_runner.explorer.cost_estimate import format_reported_usd
from careerbench_runner.explorer.pricing_display import cache_writes, format_precise_usd, run_grading_cost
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


def cost_label(amount: float | None) -> str:
    if amount is None:
        return "unknown"
    return format_precise_usd(amount)


def total_cache_writes(store: dict | None, side: str) -> int:
    """All TTLs of one side's (or stage's) writes in a ``cache_write_tokens`` JSON column."""
    by_ttl = (store or {}).get(side) or {}
    total = 0
    for count in by_ttl.values():
        total += int(count or 0)
    return total


def cache_read_summary(prompt_tokens: int, cached_tokens: int, written_tokens: int) -> str:
    """"60% read from cache (12,000 read · 3,000 written · 5,000 uncached)".

    For columns where ``prompt_tokens`` excludes cache reads and includes cache writes
    (learner, gate and judge usage).
    """
    total_prompt = prompt_tokens + cached_tokens
    if total_prompt == 0:
        return "—"
    read_share = cached_tokens / total_prompt
    uncached = max(0, prompt_tokens - written_tokens)
    return (
        f"{read_share:.0%} read from cache "
        f"({cached_tokens:,} read · {written_tokens:,} written · {uncached:,} uncached)"
    )


class UnknownCostFilter(admin.SimpleListFilter):
    """Conversations whose learner or AI coach cost was never recorded (null, not $0)."""

    title = "unknown cost"
    parameter_name = "unknown_cost"

    def lookups(self, request: HttpRequest, model_admin: admin.ModelAdmin) -> list[tuple[str, str]]:
        return [
            ("learner", "Learner cost unknown"),
            ("coach", "AI coach cost unknown"),
            ("either", "Either unknown"),
        ]

    def queryset(self, request: HttpRequest, queryset: QuerySet[Transcript]) -> QuerySet[Transcript]:
        if self.value() == "learner":
            return queryset.filter(persona_total_cost__isnull=True)
        if self.value() == "coach":
            return queryset.filter(total_cost__isnull=True)
        if self.value() == "either":
            return queryset.filter(Q(persona_total_cost__isnull=True) | Q(total_cost__isnull=True))
        return queryset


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
        "generation_cost",
        "learner_cache_usage",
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
        "generation_cost",
        "learner_cache_usage",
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

    @admin.display(description="Generation cost")
    def generation_cost(self, obj: SyntheticJob) -> str:
        """"$12.40 (learner $8.10 · AI coach $4.30)"; null costs read as "+ unknown"."""
        if not obj.pk:
            return "—"
        totals = obj.transcripts.aggregate(
            coach=Sum("total_cost"),
            coach_unknown=Count("id", filter=Q(total_cost__isnull=True)),
            learner=Sum("persona_total_cost"),
            learner_unknown=Count("id", filter=Q(persona_total_cost__isnull=True)),
            either_unknown=Count("id", filter=Q(total_cost__isnull=True) | Q(persona_total_cost__isnull=True)),
        )
        coach_usd = totals["coach"] or 0.0
        learner_usd = totals["learner"] or 0.0
        total = format_reported_usd(coach_usd + learner_usd, totals["either_unknown"])
        learner = format_reported_usd(learner_usd, totals["learner_unknown"])
        coach = format_reported_usd(coach_usd, totals["coach_unknown"])
        summary = f"{total} (learner {learner} · AI coach {coach})"
        if totals["either_unknown"]:
            summary += f" — conversations with an unknown cost: {totals['either_unknown']}"
        return summary

    @admin.display(description="Learner prompt cache")
    def learner_cache_usage(self, obj: SyntheticJob) -> str:
        if not obj.pk:
            return "—"
        totals = obj.transcripts.aggregate(
            prompt=Sum("persona_prompt_tokens"),
            cached=Sum("persona_cached_tokens"),
            write_5m=Sum(cache_writes("persona", "5m")),
            write_1h=Sum(cache_writes("persona", "1h")),
        )
        written = (totals["write_5m"] or 0) + (totals["write_1h"] or 0)
        return cache_read_summary(totals["prompt"] or 0, totals["cached"] or 0, written)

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
        "learner_cost",
        "coach_cost",
        "created_at",
        "transcript_link",
    )
    list_filter = ("status", UnknownCostFilter, "created_at", "completed_at", "completion_reason")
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
        "learner_cache_usage",
        "coach_cache_usage",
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
                    "learner_cache_usage",
                    "coach_cache_usage",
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

    @admin.display(description="Learner cost", ordering="persona_total_cost")
    def learner_cost(self, obj: Transcript) -> str:
        return cost_label(obj.persona_total_cost)

    @admin.display(description="AI coach cost", ordering="total_cost")
    def coach_cost(self, obj: Transcript) -> str:
        return cost_label(obj.total_cost)

    @admin.display(description="Learner prompt cache")
    def learner_cache_usage(self, obj: Transcript) -> str:
        written = total_cache_writes(obj.cache_write_tokens, "persona")
        return cache_read_summary(obj.persona_prompt_tokens, obj.persona_cached_tokens, written)

    @admin.display(description="AI coach prompt cache")
    def coach_cache_usage(self, obj: Transcript) -> str:
        # No read share: interfaces disagree on whether the advisor's prompt_tokens
        # includes cache reads (OpenRouter's does, Anthropic's doesn't).
        written = total_cache_writes(obj.cache_write_tokens, "advisor")
        if obj.cached_tokens == 0 and written == 0:
            return "—"
        return f"{obj.cached_tokens:,} read · {written:,} written"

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
        "costs_incomplete",
        "created_at",
        "completed_at",
    )
    list_filter = ("status", "judge_mode", "costs_incomplete", "created_at", "completed_at")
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
        "costs_incomplete",
        "grading_cost",
        "gate_cache_usage",
        "judge_cache_usage",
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
            "Cost",
            {"fields": ("grading_cost", "costs_incomplete", "gate_cache_usage", "judge_cache_usage")},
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

    # Detail page only: these aggregate over every result of the run.
    @admin.display(description="Grading cost")
    def grading_cost(self, obj: EvalRun) -> str:
        if not obj.pk:
            return "—"
        cost = run_grading_cost(obj)
        summary = f"{cost.total_label} (gate {cost.gate_label} · judges {cost.judges_label})"
        if obj.judge_mode == "batch":
            summary += ", Batch API discount included"
        if cost.costs_incomplete:
            summary += " — incomplete: recorded before gate and judge costs were tracked separately"
        if cost.unpriced_models:
            unpriced = ", ".join(cost.unpriced_models)
            summary += f" — no price on file for {unpriced}"
        return summary

    def stage_cache_usage(self, obj: EvalRun, stage: str) -> str:
        if not obj.pk:
            return "—"
        totals = obj.results.aggregate(
            prompt=Sum(f"{stage}_prompt_tokens"),
            cached=Sum(f"{stage}_cached_tokens"),
            write_5m=Sum(cache_writes(stage, "5m")),
            write_1h=Sum(cache_writes(stage, "1h")),
        )
        written = (totals["write_5m"] or 0) + (totals["write_1h"] or 0)
        return cache_read_summary(totals["prompt"] or 0, totals["cached"] or 0, written)

    @admin.display(description="Gate prompt cache")
    def gate_cache_usage(self, obj: EvalRun) -> str:
        return self.stage_cache_usage(obj, "applicability")

    @admin.display(description="Judge prompt cache")
    def judge_cache_usage(self, obj: EvalRun) -> str:
        return self.stage_cache_usage(obj, "judge")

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
        "gate_cache_usage",
        "judge_cache_usage",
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
                    "gate_cache_usage",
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
                    "judge_cache_usage",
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

    @admin.display(description="Gate prompt cache")
    def gate_cache_usage(self, obj: EvalResult) -> str:
        written = total_cache_writes(obj.cache_write_tokens, "applicability")
        return cache_read_summary(obj.applicability_prompt_tokens, obj.applicability_cached_tokens, written)

    @admin.display(description="Judge prompt cache")
    def judge_cache_usage(self, obj: EvalResult) -> str:
        written = total_cache_writes(obj.cache_write_tokens, "judge")
        return cache_read_summary(obj.judge_prompt_tokens, obj.judge_cached_tokens, written)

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
