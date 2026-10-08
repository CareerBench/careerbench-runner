"""Staff-gated, server-rendered Synthetic Eval Explorer views."""
from __future__ import annotations

import uuid

from django.contrib.admin.views.decorators import staff_member_required
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render

from careerbench_runner.jobs.models import EvalRun, SyntheticJob, Transcript
from careerbench_runner.explorer import queries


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
