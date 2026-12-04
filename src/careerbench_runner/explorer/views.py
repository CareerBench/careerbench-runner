"""Staff-gated, server-rendered Synthetic Eval Explorer views.

Browsing needs only a staff login. Everything that spends provider money needs the matching
Django model permission as well (superusers have them all): ``jobs.add_syntheticjob`` for
datasets, ``jobs.add_evalrun`` for evaluations, ``targets.add_target`` for targets.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import permission_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from careerbench_runner.content.labels import latest_snapshot
from careerbench_runner.core.errors import MissingProviderKey
from careerbench_runner.evals.judges import JUDGE_SOURCE_OVERRIDE
from careerbench_runner.evals.services import EvalRunSubmissionService
from careerbench_runner.jobs.admission import ConcurrencyLimitReached
from careerbench_runner.jobs.models import EvalRun, SyntheticJob, Transcript
from careerbench_runner.jobs.services import JobResumeService, JobRetrievalService, JobSubmissionService
from careerbench_runner.explorer import queries
from careerbench_runner.explorer.cost_estimate import measure_transcript_tokens
from careerbench_runner.explorer.evaluate_queries import (
    DatasetTile,
    build_eval_run_cost_review,
    list_dataset_tiles,
    list_recent_eval_runs,
)
from careerbench_runner.explorer.forms import (
    LLM_INTERFACES,
    PAIR_MODE_SAMPLE,
    EvaluateForm,
    JobForm,
    TargetForm,
    default_interface_key,
    interface_tiles,
)
from careerbench_runner.explorer.model_suggestions import model_suggestions
from careerbench_runner.explorer.pools import ContentPool
from careerbench_runner.explorer.list_filters import build_datasets_page, build_runs_page
from careerbench_runner.explorer.run_overview import (
    OVERVIEW_TABS,
    build_conversation_rows,
    build_eval_rows,
    build_run_overview,
    run_csv,
)
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.registry import registry
from careerbench_runner.targets.services import NoDefaultTarget, TargetService


@dataclass
class NextStep:
    """The "Next step" card (_next_step.html); no url means the step isn't available yet."""

    title: str
    text: str
    url: str = ""
    label: str = ""


def _is_htmx(request: HttpRequest) -> bool:
    # Going back to a page htmx no longer has cached re-requests it with HX-Request set, but it
    # needs the whole page, not the fragment a tab or filter swap would get.
    if request.headers.get("HX-History-Restore-Request") == "true":
        return False
    return request.headers.get("HX-Request") == "true"


def _hx_target(request: HttpRequest) -> str:
    return request.headers.get("HX-Target", "")


def _get_run(run_uuid: uuid.UUID) -> EvalRun:
    return get_object_or_404(
        EvalRun.objects.select_related("synthetic_job"), uuid=run_uuid
    )


RUN_TABS_TARGET = "run-tabs"


def render_run_page(request: HttpRequest, run: EvalRun, run_tab: str, context: dict) -> HttpResponse:
    """One tab of a run's page: only the tab bar and its content when htmx switches tabs, else the whole page."""
    context["run"] = run
    context["run_tab"] = run_tab
    if _is_htmx(request) and _hx_target(request) == RUN_TABS_TARGET:
        return render(request, "explorer/_run_tabs.html", context)
    overview = build_run_overview(run)
    context["overview"] = overview
    context["summary"] = overview.summary
    return render(request, "explorer/run_overview.html", context)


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


def home(request: HttpRequest) -> HttpResponse:
    """Everyone lands on Start here (or its login)."""
    return redirect("explorer:start_here")


@staff_member_required
def runs_list(request: HttpRequest) -> HttpResponse:
    context = {
        "page": build_runs_page(request.GET),
        "active_jobs": SyntheticJob.objects.active().count(),
    }
    return render(request, "explorer/runs_list.html", context)


@dataclass
class FilterTab:
    label: str
    value: str
    url: str
    selected: bool


def status_filter_tabs(base_url: str, choices: list[tuple[str, str]], current: str, extra_query: str = "") -> list[FilterTab]:
    """One tab per (label, value); the empty value is "All". ``extra_query`` keeps other filters."""
    tabs = []
    for label, value in choices:
        params = []
        if extra_query:
            params.append(extra_query)
        if value:
            params.append(f"status={value}")
        url = base_url
        if params:
            url = f"{base_url}?{'&'.join(params)}"
        tabs.append(FilterTab(label=label, value=value, url=url, selected=value == current))
    return tabs


DATASET_STATUS_CHOICES = [("All", ""), ("Completed", "completed"), ("Generating", "generating"), ("Failed", "failed")]


@staff_member_required
def jobs_list(request: HttpRequest) -> HttpResponse:
    status = request.GET.get("status", "")
    if status not in queries.JOB_STATUS_FILTERS:
        status = ""
    jobs = queries.list_job_summaries(status=status)
    any_active = any(job.is_active for job in jobs)
    context = {
        "jobs": jobs,
        "page": build_datasets_page(request.GET, jobs),
        "any_active": any_active,
        "status_filter": status,
        "status_tabs": status_filter_tabs(reverse("explorer:jobs_list"), DATASET_STATUS_CHOICES, status),
    }
    return render(request, "explorer/jobs_list.html", context)


@staff_member_required
def job_detail(request: HttpRequest, job_uuid: uuid.UUID) -> HttpResponse:
    job = get_object_or_404(
        SyntheticJob.objects.select_related("target"), uuid=job_uuid
    )
    try:
        page = int(request.GET.get("page", "1"))
    except ValueError:
        page = 1
    pass_run_uuid = parse_uuid_param(request.GET.get("run", ""))
    detail = queries.build_job_detail(
        job, status=request.GET.get("status", ""), page=page, pass_run_uuid=pass_run_uuid
    )
    next_step = evaluate_next_step(detail.summary) if request.user.has_perm("jobs.add_evalrun") else None
    context = {
        "detail": detail,
        "next_step": next_step,
        "can_resume": can_resume(request.user, job),
        "status_choices": [
            ("All", ""),
            ("Completed", "completed"),
            ("In progress", "in_progress"),
            ("Pending", "pending"),
            ("Failed", "failed"),
        ],
    }
    return render(request, "explorer/job_detail.html", context)


def parse_uuid_param(raw: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(raw.strip())
    except ValueError:
        return None


@staff_member_required
def job_progress(request: HttpRequest, job_uuid: uuid.UUID) -> HttpResponse:
    """The dataset page's progress bar (polled by htmx); once generation stops, reload the page."""
    job = get_object_or_404(SyntheticJob.objects.select_related("target"), uuid=job_uuid)
    summary = queries.build_job_summary(job)
    if not summary.is_active:
        response = HttpResponse()
        response["HX-Refresh"] = "true"
        return response
    return render(request, "explorer/_job_progress.html", {"summary": summary})


def evaluate_next_step(summary: queries.JobSummary) -> NextStep | None:
    """None once the dataset has been evaluated, or when nothing finished (resuming comes first)."""
    if summary.eval_run_count:
        return None
    if summary.is_active:
        return NextStep(
            title="Evaluate this dataset",
            text="Once every conversation finishes, you can score the dataset against the quality criteria. Reload this page to check progress.",
        )
    finished = summary.transcripts_completed
    if finished == 0:
        return None
    noun = "conversation is" if finished == 1 else "conversations are"
    return NextStep(
        title="Evaluate this dataset",
        text=f"{finished:,} finished {noun} ready to be scored against the quality criteria.",
        url=f"{reverse('explorer:evaluation_new')}?dataset={summary.uuid}",
        label="Set up an evaluation",
    )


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
    """The Run details modal (htmx). A plain visit goes to the run's page, which can open it."""
    run = _get_run(run_uuid)
    if not _is_htmx(request):
        return redirect("explorer:run_overview", run.uuid)
    detail = queries.build_run_detail(run)
    return render(request, "explorer/_run_detail.html", {"detail": detail})


@staff_member_required
def run_overview(request: HttpRequest, run_uuid: uuid.UUID) -> HttpResponse:
    run = _get_run(run_uuid)
    tab = request.GET.get("tab", "evals")
    if tab not in OVERVIEW_TABS:
        tab = "evals"
    if tab == "conversations":
        context = {"conversation_rows": build_conversation_rows(run)}
    else:
        context = {"eval_rows": build_eval_rows(run)}
    return render_run_page(request, run, tab, context)


@staff_member_required
def run_export_csv(request: HttpRequest, run_uuid: uuid.UUID) -> HttpResponse:
    """Per-eval (default) or per-conversation (``?by=conversation``) tokens and derived grading dollars."""
    run = _get_run(run_uuid)
    by = request.GET.get("by", "eval")
    if by not in ("eval", "conversation"):
        by = "eval"
    response = HttpResponse(run_csv(run, by), content_type="text/csv")
    filename = f"eval_run_{str(run.uuid)[:8]}_by_{by}.csv"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@staff_member_required
def run_progress(request: HttpRequest, run_uuid: uuid.UUID) -> HttpResponse:
    """The run header's progress bar (polled by htmx); once the run is done, reload the page for its results."""
    run = _get_run(run_uuid)
    progress = queries.build_run_progress(run)
    if not progress.is_active:
        response = HttpResponse()
        response["HX-Refresh"] = "true"
        return response
    return render(request, "explorer/_run_progress.html", {"progress": progress})


@staff_member_required
def grid(request: HttpRequest, run_uuid: uuid.UUID) -> HttpResponse:
    run = _get_run(run_uuid)
    sort = request.GET.get("sort", "catalog")
    grid_vm = queries.build_grid(run, sort=sort)
    if _is_htmx(request) and _hx_target(request) != RUN_TABS_TARGET:
        return render(request, "explorer/_grid_body.html", {"grid": grid_vm})
    return render_run_page(request, run, "grid", {"grid": grid_vm})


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
    if not _is_htmx(request) or _hx_target(request) == RUN_TABS_TARGET:
        return render_run_page(request, run, "criteria", context)
    if _hx_target(request) == "evals-panel":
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
def eval_result(
    request: HttpRequest, run_uuid: uuid.UUID, transcript_uuid: uuid.UUID, eval_id: uuid.UUID
) -> HttpResponse:
    run = _get_run(run_uuid)
    try:
        view = queries.build_eval_result(run, transcript_uuid, eval_id, focus_step=request.GET.get("step", ""))
    except Exception as exc:  # noqa: BLE001 - surface as 404
        raise Http404(str(exc)) from exc
    return render(request, "explorer/_eval_result.html", {"view": view, "run": run})


@staff_member_required
def eval_steps(request: HttpRequest, run_uuid: uuid.UUID, eval_id: uuid.UUID) -> HttpResponse:
    """An eval declared as steps, across a run: one row per conversation and judge slot, one column per step."""
    from careerbench_runner.explorer.dag_queries import build_step_grid

    run = _get_run(run_uuid)
    try:
        grid = build_step_grid(run, eval_id, queries.result_status)
    except Exception as exc:  # noqa: BLE001 - surface as 404
        raise Http404(str(exc)) from exc
    return render(request, "explorer/eval_steps.html", {"grid": grid, "run": run})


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
@require_http_methods(["GET", "POST"])
def targets_list(request: HttpRequest) -> HttpResponse:
    """Create a target, with the saved targets alongside. Any staff login sees the saved targets."""
    if request.method == "POST" and not request.user.has_perm("targets.add_target"):
        raise PermissionDenied
    form = TargetForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            target = TargetService().create(form.to_schema())
        except ValueError as exc:
            form.add_error(None, str(exc))
        else:
            if target.status != TargetStatus.READY:
                messages.success(request, f"Target {target.name} saved ({target.status}).")
            return redirect(f"{reverse('explorer:targets_list')}?saved={target.uuid}")
    chosen_interface = form["interface"].value() or default_interface_key()
    context = {
        "next_step": generate_next_step(request.GET.get("saved", ""))
        if request.user.has_perm("jobs.add_syntheticjob")
        else None,
        "form": form,
        "chosen_interface": chosen_interface,
        "llm_interfaces": " ".join(LLM_INTERFACES),
        "fielded_interfaces": " ".join((*LLM_INTERFACES, *form.interface_forms)),
        "interface_tiles": interface_tiles(),
        "model_suggestions": model_suggestions(),
        "targets": queries.list_target_rows(),
    }
    return render(request, "explorer/targets_list.html", context)


def generate_next_step(saved_uuid: str) -> NextStep | None:
    """The card shown after a target is saved; only a ready target can generate a dataset."""
    if not saved_uuid:
        return None
    try:
        target_uuid = uuid.UUID(saved_uuid)
    except ValueError:
        return None
    target = Target.objects.filter(uuid=target_uuid, status=TargetStatus.READY).first()
    if target is None:
        return None
    return NextStep(
        title=f"Generate a dataset with {target.name}",
        text=f"{target.name} is saved. Pair personas with goals and have each pair hold a conversation with it.",
        url=f"{reverse('explorer:job_new')}?target={target.uuid}",
        label="Set up a dataset",
    )


TEST_MESSAGE = "Hi! I'm a student thinking about my career. Can you help me figure out where to start?"


@staff_member_required
@permission_required("targets.add_target", raise_exception=True)
@require_POST
def target_test_message(request: HttpRequest) -> HttpResponse:
    """One real message to the advisor the unsaved form describes; returns the status block (htmx)."""
    form = TargetForm(request.POST, for_test_message=True)
    context: dict = {"ok": False, "message": TEST_MESSAGE}
    if not form.is_valid():
        problems = []
        for field_name, errors in form.errors.items():
            field = form.fields.get(field_name)
            for error in errors:
                if field is None:
                    problems.append(error)
                else:
                    problems.append(f"{field.label or field_name.replace('_', ' ')}: {error}")
        context["error"] = "; ".join(problems)
        return render(request, "explorer/_target_test_result.html", context)

    interface = registry.get(form.cleaned_data["interface"])
    if not interface.can_send_test_message:
        context["error"] = f"{interface.display_name} targets can't send a test message."
        return render(request, "explorer/_target_test_result.html", context)
    try:
        turn = interface.send_test_message(form.creation_options(), TEST_MESSAGE)
    except MissingProviderKey as exc:
        context["error"] = str(exc)
        context["missing_key"] = True
        return render(request, "explorer/_target_test_result.html", context)
    except ValueError as exc:
        context["error"] = str(exc)
        return render(request, "explorer/_target_test_result.html", context)

    elapsed_ms = (turn.latency_data or {}).get("total_duration_ms") or 0
    context.update({"ok": True, "reply": turn.advisor_text, "seconds": elapsed_ms / 1000})
    return render(request, "explorer/_target_test_result.html", context)


def whole_number(raw: object) -> int:
    """A number field's raw value for the live summary; anything unparseable counts as 0."""
    try:
        number = int(str(raw))
    except ValueError:
        return 0
    return max(0, number)


def generate_summary(form: JobForm, pools: list[ContentPool], target_rows: list[queries.TargetRow]) -> dict:
    """The "What will run" card's first paint; job_new.html recomputes the same values as the form changes."""
    persona_count = pools[0].count
    goal_count = pools[1].count
    every_pair = persona_count * goal_count
    if form["pair_mode"].value() == PAIR_MODE_SAMPLE:
        requested = whole_number(form["sample_size"].value())
        pairs = min(requested, every_pair)
        pairs_text = f"{pairs:,} of {every_pair:,}"
    else:
        pairs = every_pair
        pairs_text = f"{pairs:,}"
    runs = whole_number(form["multiplier"].value())
    turns = whole_number(form["max_turns"].value())
    conversations = pairs * runs

    chosen_target = str(form["target"].value() or "")
    target_name = "—"
    for row in target_rows:
        if str(row.uuid) == chosen_target:
            target_name = row.name
    typed_name = (form["job_name"].value() or "").strip()
    dataset_label = typed_name or "—"

    if conversations and (typed_name or target_name != "—"):
        note = "Conversations save as they finish. You can evaluate the dataset once it completes."
    else:
        note = "Choose a target and at least one persona and goal."
    return {
        "total": f"{conversations:,}",
        "every_pair": f"{every_pair:,}",
        "caption": f"conversations, up to {conversations * turns:,} advisor turns",
        "rows": [
            {"key": "dataset", "label": "Dataset", "value": dataset_label},
            {"key": "target", "label": "Target", "value": target_name},
            {"key": "personas", "label": "Personas", "value": f"{persona_count:,}"},
            {"key": "goals", "label": "Goals", "value": f"{goal_count:,}"},
            {"key": "pairs", "label": "Pairs", "value": pairs_text},
            {"key": "runs", "label": "Runs per pair", "value": f"{runs:,}"},
        ],
        "note": note,
    }


def render_job_new(request: HttpRequest, form: JobForm) -> HttpResponse:
    pools = form.pools()
    target_rows = []
    for row in queries.list_target_rows():
        if row.is_ready:
            target_rows.append(row)
    snapshot = latest_snapshot()
    taken_job_names = list(SyntheticJob.objects.exclude(name="").values_list("name", flat=True))
    taken_slugs = set()
    for name in taken_job_names:
        taken_slugs.add(slugify(name))
    today = timezone.localdate()
    context = {
        "form": form,
        "pools": pools,
        "target_rows": target_rows,
        "chosen_target": str(form["target"].value() or ""),
        "summary": generate_summary(form, pools, target_rows),
        "content_version": snapshot.version_label if snapshot else "",
        "recent_jobs": queries.list_job_summaries(limit=4),
        "taken_slugs": sorted(taken_slugs),
        "taken_job_names": taken_job_names,
        "today_label": f"{today:%b} {today.day}",
        "model_suggestions": model_suggestions(),
    }
    return render(request, "explorer/job_new.html", context)


def default_job_target(requested: str) -> str:
    """The target to preselect: the one asked for, else the default target, else the first ready one."""
    if requested:
        return requested
    try:
        return str(TargetService().default().uuid)
    except NoDefaultTarget:
        pass
    first_ready = Target.objects.filter(status=TargetStatus.READY).order_by("name").first()
    if first_ready is None:
        return ""
    return str(first_ready.uuid)


@staff_member_required
@permission_required("jobs.add_syntheticjob", raise_exception=True)
@require_http_methods(["GET", "POST"])
def job_new(request: HttpRequest) -> HttpResponse:
    """Two steps: the form, then a cost review that must be confirmed before anything runs."""
    if request.method == "GET":
        # The API creates the default (echo) target on first use; default_job_target does the same,
        # so the picker is never empty.
        initial = {"target": default_job_target(request.GET.get("target", ""))}
        return render_job_new(request, JobForm(initial=initial))

    form = JobForm(request.POST)
    action = request.POST.get("action", "review")
    if not form.is_valid() or action == "edit":
        return render_job_new(request, form)

    if action != "start":
        review = queries.build_new_job_cost_review(
            form.cleaned_data["target"], form.conversation_count, form.persona_llm, form.cleaned_data["max_turns"]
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
        messages.success(request, f"Dataset started: {total} conversation{'s' if total != 1 else ''} queued.")
        return redirect("explorer:job_detail", accepted.synthetic_job_id)
    return render_job_new(request, form)


def evaluate_summary(form: EvaluateForm, eval_pool: ContentPool, tiles: list[DatasetTile]) -> dict:
    """The "What will run" card's first paint; evaluation_new.html recomputes it as the form changes."""
    chosen_dataset = str(form["dataset"].value() or "")
    conversations = 0
    dataset_name = "—"
    for tile in tiles:
        if str(tile.uuid) == chosen_dataset and not tile.disabled:
            conversations = tile.conversations
            dataset_name = tile.name

    override = form["judge_source"].value() == JUDGE_SOURCE_OVERRIDE
    slots_per_pair = 0
    selected = set(eval_pool.selected_values)
    for item, entry in zip(eval_pool.items, eval_pool.script_entries):
        if item.value not in selected:
            continue
        if override:
            slots_per_pair += 1
        else:
            slots_per_pair += entry.get("slots", 1)

    eval_count = eval_pool.count
    evals_text = f"{eval_count}"
    if form["include_drafts"].value() is True:
        evals_text += " (with proposed)"
    if conversations and eval_count:
        note = "Judge calls depend on how many pairs each applicability gate lets through, so the final count is usually lower."
    else:
        note = "Choose a finished dataset and at least one criterion."
    return {
        "total": f"{conversations * eval_count:,}",
        "caption": f"conversation × criterion pairs ({conversations:,} conversations × {eval_count} criteria)",
        "rows": [
            {"key": "dataset", "label": "Dataset", "value": dataset_name},
            {"key": "evals", "label": "Criteria", "value": evals_text},
            {"key": "judges", "label": "Judges", "value": "Override" if override else "As configured"},
            {"key": "calls", "label": "Upper bound on judge calls", "value": f"{conversations * slots_per_pair:,}"},
        ],
        "note": note,
    }


def render_evaluation_new(request: HttpRequest, form: EvaluateForm) -> HttpResponse:
    eval_pool = form.pool()
    tiles = list_dataset_tiles()
    snapshot = latest_snapshot()
    draft_count = 0
    for eval_definition in form.eval_rows:
        if eval_definition.status != "published":
            draft_count += 1
    today = timezone.localdate()
    taken_run_names = list(EvalRun.objects.exclude(name="").values_list("name", flat=True))
    context = {
        "form": form,
        "pool": eval_pool,
        "dataset_tiles": tiles,
        "chosen_dataset": str(form["dataset"].value() or ""),
        "draft_count": draft_count,
        "summary": evaluate_summary(form, eval_pool, tiles),
        "content_version": snapshot.version_label if snapshot else "",
        "recent_runs": list_recent_eval_runs(),
        "today_label": f"{today:%b} {today.day}",
        "taken_run_names": taken_run_names,
    }
    return render(request, "explorer/evaluation_new.html", context)


def default_dataset(requested: str, tiles: list[DatasetTile]) -> str:
    """The dataset to preselect: the one asked for, else the newest one that can be evaluated."""
    if requested:
        return requested
    for tile in tiles:
        if not tile.disabled:
            return str(tile.uuid)
    return ""


@staff_member_required
@permission_required("jobs.add_evalrun", raise_exception=True)
@require_http_methods(["GET", "POST"])
def evaluation_new(request: HttpRequest) -> HttpResponse:
    """Like job_new: the form, then a cost review that must be confirmed before any judge runs."""
    if request.method == "GET":
        initial = {"dataset": default_dataset(request.GET.get("dataset", ""), list_dataset_tiles())}
        return render_evaluation_new(request, EvaluateForm(initial=initial))

    form = EvaluateForm(request.POST)
    action = request.POST.get("action", "review")
    if not form.is_valid() or action == "edit":
        return render_evaluation_new(request, form)

    if action != "start":
        dataset = form.cleaned_data["dataset"]
        review = build_eval_run_cost_review(
            dataset.name,
            form.conversation_count,
            form.chosen_evals,
            form.cleaned_data["judge_source"],
            form.judge_panel(),
            measure_transcript_tokens(dataset),
            form.cleaned_data["judge_mode"],
        )
        return render(request, "explorer/evaluation_review.html", {"form": form, "review": review})

    try:
        accepted = EvalRunSubmissionService().submit(form.to_schema())
    except ConcurrencyLimitReached as exc:
        form.add_error(None, concurrency_message(exc))
    except ValueError as exc:
        form.add_error(None, str(exc))
    else:
        pairs = accepted.tasks_total
        messages.success(request, f"Evaluation started: {pairs} pair{'s' if pairs != 1 else ''} queued.")
        if accepted.skipped_evals:
            left_out = "; ".join(f"{item.slug}: {item.reason}" for item in accepted.skipped_evals)
            messages.warning(request, f"Left out evals that can't run here: {left_out}")
        return redirect("explorer:evals", accepted.eval_run_id)
    return render_evaluation_new(request, form)


def can_resume(user, job: SyntheticJob) -> bool:
    """Resuming a job whose auto-eval has not run yet also starts the judges, so it needs both permissions."""
    if not user.has_perm("jobs.add_syntheticjob"):
        return False
    starts_auto_eval = job.auto_evaluate and not job.eval_runs.exists()
    return not starts_auto_eval or user.has_perm("jobs.add_evalrun")


@staff_member_required
@require_http_methods(["GET", "POST"])
def job_resume(request: HttpRequest, job_uuid: uuid.UUID) -> HttpResponse:
    job = get_object_or_404(SyntheticJob.objects.select_related("target"), uuid=job_uuid)
    if not can_resume(request.user, job):
        raise PermissionDenied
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
