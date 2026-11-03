"""Staff-gated, server-rendered Synthetic Eval Explorer views."""
from __future__ import annotations

import uuid

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.text import slugify
from django.views.decorators.http import require_GET, require_http_methods

from careerbench_runner.jobs.admission import ConcurrencyLimitReached
from careerbench_runner.jobs.models import EvalRun, SyntheticJob, Transcript
from careerbench_runner.jobs.services import JobResumeService, JobRetrievalService, JobSubmissionService
from careerbench_runner.explorer import queries
from careerbench_runner.explorer.forms import LLM_INTERFACES, JobForm, TargetForm
from careerbench_runner.explorer.model_suggestions import model_suggestions
from careerbench_runner.targets.registry import registry
from careerbench_runner.targets.services import NoDefaultTarget, TargetService


def _is_htmx(request: HttpRequest) -> bool:
    return request.headers.get("HX-Request") == "true"


def _hx_target(request: HttpRequest) -> str:
    return request.headers.get("HX-Target", "")


def _get_run(run_uuid: uuid.UUID) -> EvalRun:
    return get_object_or_404(
        EvalRun.objects.select_related("synthetic_job"), uuid=run_uuid
    )


def _parse_run_uuids(raw: str) -> list[uuid.UUID]:
    """Parse a comma-separated ?runs= param into 2-3 unique UUIDs (order kept)."""
    parsed: list[uuid.UUID] = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        try:
            value = uuid.UUID(token)
        except ValueError:
            continue
        if value not in parsed:
            parsed.append(value)
    return parsed


def _load_compare_runs(request: HttpRequest) -> list[EvalRun] | None:
    """Resolve the ?runs= param to 2-3 EvalRuns, or None if invalid."""
    run_uuids = _parse_run_uuids(request.GET.get("runs", ""))
    if not 2 <= len(run_uuids) <= 3:
        return None
    runs_by_uuid = {
        run.uuid: run
        for run in EvalRun.objects.select_related("synthetic_job").filter(
            uuid__in=run_uuids
        )
    }
    runs = [runs_by_uuid[value] for value in run_uuids if value in runs_by_uuid]
    if len(runs) < 2:
        return None
    return runs


@staff_member_required
def runs_list(request: HttpRequest) -> HttpResponse:
    summaries = queries.list_run_summaries()
    active_jobs = SyntheticJob.objects.active().count()
    return render(
        request,
        "explorer/runs_list.html",
        {"runs": summaries, "active_jobs": active_jobs},
    )


@staff_member_required
def jobs_list(request: HttpRequest) -> HttpResponse:
    return render(
        request, "explorer/jobs_list.html", {"jobs": queries.list_job_summaries()}
    )


@staff_member_required
def job_detail(request: HttpRequest, job_uuid: uuid.UUID) -> HttpResponse:
    job = get_object_or_404(
        SyntheticJob.objects.select_related("target"), uuid=job_uuid
    )
    try:
        page = int(request.GET.get("page", "1"))
    except ValueError:
        page = 1
    detail = queries.build_job_detail(
        job, status=request.GET.get("status", ""), page=page
    )
    return render(request, "explorer/job_detail.html", {"detail": detail})


@staff_member_required
def job_conversation(
    request: HttpRequest, job_uuid: uuid.UUID, transcript_uuid: uuid.UUID
) -> HttpResponse:
    job = get_object_or_404(
        SyntheticJob.objects.select_related("target"), uuid=job_uuid
    )
    try:
        conv = queries.build_job_conversation(job, transcript_uuid)
    except Transcript.DoesNotExist as exc:
        raise Http404(str(exc)) from exc
    return render(request, "explorer/job_conversation.html", {"conv": conv})


@staff_member_required
def run_detail(request: HttpRequest, run_uuid: uuid.UUID) -> HttpResponse:
    run = _get_run(run_uuid)
    detail = queries.build_run_detail(run)
    return render(request, "explorer/_run_detail.html", {"detail": detail})


@staff_member_required
def grid(request: HttpRequest, run_uuid: uuid.UUID) -> HttpResponse:
    run = _get_run(run_uuid)
    sort = request.GET.get("sort", "catalog")
    grid_vm = queries.build_grid(run, sort=sort)
    if not _is_htmx(request):
        template = "explorer/grid.html"
    elif _hx_target(request) == "run-body":
        template = "explorer/_grid_view.html"
    else:
        template = "explorer/_grid_body.html"
    return render(request, template, {"grid": grid_vm})


@staff_member_required
def axis_prompt(
    request: HttpRequest, run_uuid: uuid.UUID, kind: str, axis_id: uuid.UUID
) -> HttpResponse:
    _get_run(run_uuid)
    if kind not in ("persona", "goal"):
        raise Http404("Unknown axis kind")
    try:
        prompt = queries.build_axis_prompt(kind, axis_id)
    except Exception as exc:  # noqa: BLE001 - surface as 404
        raise Http404(str(exc)) from exc
    return render(request, "explorer/_axis_prompt.html", {"prompt": prompt})


@staff_member_required
def evals(request: HttpRequest, run_uuid: uuid.UUID) -> HttpResponse:
    run = _get_run(run_uuid)
    tab = request.GET.get("tab", "llm")
    if tab not in ("llm", "deterministic"):
        tab = "llm"
    sort = request.GET.get("sort", "pass_asc")
    goals = _parse_uuid_list(request, "goal")
    page = queries.build_evals(run, sort=sort, tab=tab, goals=goals)
    context = {
        "summary": page.summary,
        "stats": page.stats,
        "sort": page.sort,
        "run": run,
        "tab": page.tab,
        "deterministic": page.deterministic,
        "goals": page.goals,
        "goal_options": page.goal_options,
        "goal_summary": page.goal_summary,
        "filter_qs": page.filter_qs,
    }
    if not _is_htmx(request):
        template = "explorer/evals.html"
    elif _hx_target(request) == "run-body":
        template = "explorer/_evals_view.html"
    elif _hx_target(request) == "evals-panel":
        template = "explorer/_evals_panel.html"
    elif tab == "deterministic":
        template = "explorer/_deterministic_body.html"
    else:
        template = "explorer/_evals_body.html"
    return render(request, template, context)


@staff_member_required
def eval_definition(
    request: HttpRequest, run_uuid: uuid.UUID, eval_id: uuid.UUID
) -> HttpResponse:
    run = _get_run(run_uuid)
    try:
        view = queries.build_eval_definition(run, eval_id)
    except Exception as exc:  # noqa: BLE001 - surface as 404
        raise Http404(str(exc)) from exc
    return render(
        request, "explorer/_eval_definition.html", {"view": view, "run": run}
    )


@staff_member_required
def conversation(
    request: HttpRequest, run_uuid: uuid.UUID, transcript_uuid: uuid.UUID
) -> HttpResponse:
    run = _get_run(run_uuid)
    try:
        conv = queries.build_conversation(run, transcript_uuid)
    except Exception as exc:  # noqa: BLE001 - surface as 404
        raise Http404(str(exc)) from exc
    return render(request, "explorer/conversation.html", {"conv": conv, "run": run})


def _resolve_baseline(request: HttpRequest, runs: list[EvalRun]) -> uuid.UUID:
    raw = request.GET.get("baseline", "")
    try:
        requested = uuid.UUID(raw)
    except ValueError:
        return runs[0].uuid
    known = {run.uuid for run in runs}
    return requested if requested in known else runs[0].uuid


def _parse_uuid_list(request: HttpRequest, name: str) -> list[uuid.UUID]:
    values: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for raw in request.GET.getlist(name):
        raw = (raw or "").strip()
        if not raw:
            continue
        try:
            value = uuid.UUID(raw)
        except ValueError:
            continue
        if value in seen:
            continue
        seen.add(value)
        values.append(value)
    return values


@staff_member_required
def compare(request: HttpRequest) -> HttpResponse:
    runs = _load_compare_runs(request)
    if runs is None:
        return redirect("explorer:runs_list")

    baseline_uuid = _resolve_baseline(request, runs)
    tab = request.GET.get("tab", "llm")
    if tab not in ("llm", "deterministic"):
        tab = "llm"
    sort = request.GET.get("sort", "divergent")
    goals = _parse_uuid_list(request, "goal")
    comparison = queries.build_comparison(
        runs,
        baseline_uuid,
        tab=tab,
        sort=sort,
        goals=goals,
    )

    context = {"cmp": comparison}
    if _is_htmx(request) and _hx_target(request) == "compare-body":
        template = "explorer/_compare_body.html"
    else:
        template = "explorer/compare.html"
    return render(request, template, context)


@staff_member_required
def compare_conversation(request: HttpRequest) -> HttpResponse:
    runs = _load_compare_runs(request)
    if runs is None:
        return redirect("explorer:runs_list")

    baseline_uuid = _resolve_baseline(request, runs)
    eval_content_id = None
    raw_eval = request.GET.get("eval", "")
    if raw_eval:
        try:
            eval_content_id = uuid.UUID(raw_eval)
        except ValueError:
            eval_content_id = None
    try:
        cell_index = int(request.GET.get("cell", "0"))
    except ValueError:
        cell_index = 0

    conv = queries.build_comparison_conversation(
        runs,
        baseline_uuid,
        eval_content_id,
        cell_index,
        goals=_parse_uuid_list(request, "goal"),
    )
    context = {"conv": conv}
    if _is_htmx(request) and _hx_target(request) == "compare-conv":
        template = "explorer/_compare_conversation_body.html"
    else:
        template = "explorer/compare_conversation.html"
    return render(request, template, context)


@staff_member_required
def compare_picker(request: HttpRequest, run_uuid: uuid.UUID) -> HttpResponse:
    run = _get_run(run_uuid)
    others = [
        summary
        for summary in queries.list_run_summaries()
        if summary.uuid != run.uuid
    ]
    return render(
        request,
        "explorer/_compare_picker.html",
        {"run": run, "others": others},
    )


# ── Targets and job actions ──────────────────────────────────────────────────


def concurrency_message(exc: ConcurrencyLimitReached) -> str:
    return (
        f"Queue {exc.queue} is at its concurrency cap ({exc.active_tasks}/{exc.max_concurrent_tasks}). "
        "Try again when running work finishes."
    )


@staff_member_required
@require_GET
def targets_list(request: HttpRequest) -> HttpResponse:
    return render(request, "explorer/targets_list.html", {"targets": queries.list_target_rows()})


@staff_member_required
@require_http_methods(["GET", "POST"])
def target_new(request: HttpRequest) -> HttpResponse:
    form = TargetForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            target = TargetService().create(form.to_schema())
        except ValueError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f"Target {target.name} created ({target.status}).")
            return redirect("explorer:targets_list")
    context = {
        "form": form,
        "llm_interfaces": " ".join(LLM_INTERFACES),
        "interfaces": registry.all(),
        "model_suggestions": model_suggestions(),
    }
    return render(request, "explorer/target_new.html", context)


@staff_member_required
@require_http_methods(["GET", "POST"])
def job_new(request: HttpRequest) -> HttpResponse:
    """Two steps: the form, then a cost review that must be confirmed before anything runs."""
    if request.method == "GET":
        # The API creates the default (echo) target on first use; do the same so the picker is never empty.
        try:
            TargetService().default()
        except NoDefaultTarget:
            pass
        initial = {}
        if request.GET.get("target"):
            initial["target"] = request.GET["target"]
        return render(request, "explorer/job_new.html", {"form": JobForm(initial=initial)})

    form = JobForm(request.POST)
    action = request.POST.get("action", "review")
    if not form.is_valid() or action == "edit":
        return render(request, "explorer/job_new.html", {"form": form})

    if action != "start":
        review = queries.build_new_job_cost_review(
            form.cleaned_data["target"], form.conversation_count, form.chosen_eval_ids
        )
        return render(request, "explorer/job_review.html", {"form": form, "review": review})

    try:
        accepted = JobSubmissionService().submit(form.to_schema())
    except ConcurrencyLimitReached as exc:
        form.add_error(None, concurrency_message(exc))
    except ValueError as exc:
        form.add_error(None, str(exc))
    else:
        total = accepted.transcripts_total
        messages.success(request, f"Job started: {total} conversation{'s' if total != 1 else ''} queued.")
        return redirect("explorer:job_detail", accepted.synthetic_job_id)
    return render(request, "explorer/job_new.html", {"form": form})


@staff_member_required
@require_http_methods(["GET", "POST"])
def job_resume(request: HttpRequest, job_uuid: uuid.UUID) -> HttpResponse:
    job = get_object_or_404(SyntheticJob.objects.select_related("target"), uuid=job_uuid)
    if request.method == "GET":
        review = queries.build_resume_cost_review(job)
        if review.conversations == 0:
            messages.info(request, "Nothing to resume: every conversation in this job has completed.")
            return redirect("explorer:job_detail", job.uuid)
        return render(request, "explorer/job_resume.html", {"job": job, "review": review})

    try:
        accepted = JobResumeService().resume(job.uuid)
    except ConcurrencyLimitReached as exc:
        messages.error(request, concurrency_message(exc))
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        reset = accepted.transcripts_reset
        messages.success(request, f"Resumed {reset} conversation{'s' if reset != 1 else ''}.")
    return redirect("explorer:job_detail", job.uuid)


EXPORT_PAGE_SIZE = 200


@staff_member_required
@require_GET
def job_export(request: HttpRequest, job_uuid: uuid.UUID) -> JsonResponse:
    """The retrieve endpoint's payload with every transcript and its messages, as one download."""
    job = get_object_or_404(SyntheticJob, uuid=job_uuid)
    retrieval = JobRetrievalService()
    first_page = retrieval.retrieve(job.uuid, page=1, page_size=EXPORT_PAGE_SIZE, include_messages=True)
    payload = first_page.model_dump(mode="json")
    transcripts = payload["transcripts"]
    page = 1
    while page * EXPORT_PAGE_SIZE < transcripts["total"]:
        page += 1
        next_page = retrieval.retrieve(job.uuid, page=page, page_size=EXPORT_PAGE_SIZE, include_messages=True)
        next_payload = next_page.model_dump(mode="json")
        transcripts["items"].extend(next_payload["transcripts"]["items"])
    transcripts["page"] = 1
    transcripts["page_size"] = len(transcripts["items"])

    filename = f"{slugify(job.name) or 'job'}-{str(job.uuid)[:8]}.json"
    response = JsonResponse(payload, json_dumps_params={"indent": 2})
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response
