"""Bench explorer pages: browse and read the evals, personas and goals that are loaded."""
from __future__ import annotations

from pathlib import Path

import markdown
from django.contrib.admin.views.decorators import staff_member_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET

from careerbench_runner.explorer import bench_queries, candidate_queries, coverage_queries

START_HERE_PATH = Path(__file__).with_name("start_here.md")


@staff_member_required
@require_GET
def start_here(request: HttpRequest) -> HttpResponse:
    """The landing page. Its copy is start_here.md, read on every request so edits show on refresh."""
    text = START_HERE_PATH.read_text(encoding="utf-8")
    html = markdown.markdown(text, extensions=["tables", "sane_lists"])
    return render(request, "explorer/start_here.html", {"start_here_html": html})


def render_browse(request: HttpRequest, kind: str) -> HttpResponse:
    page = bench_queries.browse_page(kind, request.GET)
    return render(request, "explorer/bench_browse.html", {"page": page})


@staff_member_required
@require_GET
def bench_evals(request: HttpRequest) -> HttpResponse:
    return render_browse(request, bench_queries.KIND_EVALS)


@staff_member_required
@require_GET
def bench_dynamic_evals(request: HttpRequest) -> HttpResponse:
    return render_browse(request, bench_queries.KIND_DYNAMIC_EVALS)


@staff_member_required
@require_GET
def bench_personas(request: HttpRequest) -> HttpResponse:
    return render_browse(request, bench_queries.KIND_PERSONAS)


@staff_member_required
@require_GET
def bench_goals(request: HttpRequest) -> HttpResponse:
    return render_browse(request, bench_queries.KIND_GOALS)


@staff_member_required
@require_GET
def bench_eval(request: HttpRequest, slug: str) -> HttpResponse:
    page = bench_queries.eval_page(slug)
    # One page for both kinds of eval; the sidebar marks the catalogue it is listed in.
    nav_section = "dynamic_evals" if page.eval_definition.dag else "evals"
    return render(request, "explorer/bench_eval.html", {"page": page, "nav_section": nav_section})


@staff_member_required
@require_GET
def bench_persona(request: HttpRequest, slug: str) -> HttpResponse:
    page = bench_queries.persona_page(slug)
    return render(request, "explorer/bench_persona.html", {"page": page})


@staff_member_required
@require_GET
def bench_coverage(request: HttpRequest) -> HttpResponse:
    page = coverage_queries.coverage_page(request.GET)
    if request.GET.get("format") == "csv":
        return HttpResponse(
            coverage_queries.coverage_csv(page),
            content_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="coverage.csv"'},
        )
    return render(request, "explorer/bench_coverage.html", {"page": page})


@staff_member_required
@require_GET
def bench_goal(request: HttpRequest, slug: str) -> HttpResponse:
    page = bench_queries.goal_page(slug)
    return render(request, "explorer/bench_goal.html", {"page": page})


@staff_member_required
@require_GET
def bench_candidates(request: HttpRequest, kind: str) -> HttpResponse:
    page = candidate_queries.candidate_browse_page(kind, request.GET)
    return render(request, "explorer/bench_browse.html", {"page": page})


@staff_member_required
@require_GET
def bench_candidate(request: HttpRequest, kind: str, slug: str) -> HttpResponse:
    page = candidate_queries.candidate_page(kind, slug)
    return render(request, "explorer/bench_candidate.html", {"page": page})
