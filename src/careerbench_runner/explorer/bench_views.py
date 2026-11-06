"""Bench explorer pages: browse and read the evals, personas and goals that are loaded."""
from __future__ import annotations

from django.contrib.admin.views.decorators import staff_member_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET

from careerbench_runner.explorer import bench_queries


def render_browse(request: HttpRequest, kind: str) -> HttpResponse:
    page = bench_queries.browse_page(kind, request.GET)
    return render(request, "explorer/bench_browse.html", {"page": page})


@staff_member_required
@require_GET
def bench_evals(request: HttpRequest) -> HttpResponse:
    return render_browse(request, bench_queries.KIND_EVALS)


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
    return render(request, "explorer/bench_eval.html", {"page": page})


@staff_member_required
@require_GET
def bench_persona(request: HttpRequest, slug: str) -> HttpResponse:
    page = bench_queries.persona_page(slug)
    return render(request, "explorer/bench_persona.html", {"page": page})


@staff_member_required
@require_GET
def bench_goal(request: HttpRequest, slug: str) -> HttpResponse:
    page = bench_queries.goal_page(slug)
    return render(request, "explorer/bench_goal.html", {"page": page})
