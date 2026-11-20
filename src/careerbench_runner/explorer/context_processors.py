"""Which header nav pill is the current page, from the resolved URL name."""
from __future__ import annotations

from django.http import HttpRequest

# A run's grid and evals tabs belong to Runs, not to the Evals explorer; only the
# new-evaluation form stays under Evaluations.
NAV_SECTIONS = {
    "start_here": "start",
    "bench_evals": "evals",
    "bench_eval": "evals",  # bench_eval says "dynamic_evals" itself for an eval declared as steps
    "bench_dynamic_evals": "dynamic_evals",
    "bench_personas": "personas",
    "bench_persona": "personas",
    "bench_goals": "goals",
    "bench_goal": "goals",
    "bench_coverage": "coverage",
    "targets_list": "targets",
    "target_new": "targets",
    "job_new": "synthetic",
    "jobs_list": "datasets",
    "job_detail": "datasets",
    "job_conversation": "datasets",
    "job_resume": "datasets",
    "evaluation_new": "evaluations",
    "runs_list": "runs",
    "run_detail": "runs",
    "run_overview": "runs",
    "run_export_csv": "runs",
    "grid": "runs",
    "evals": "runs",
    "conversation": "runs",
    "compare": "runs",
    "compare_conversation": "runs",
    "settings": "settings",
}

# Candidate pages sit under the Evals, Personas or Goals section named by their URL's kind.
CANDIDATE_URL_NAMES = frozenset({"bench_candidates", "bench_candidate"})


def navigation(request: HttpRequest) -> dict[str, str]:
    match = request.resolver_match
    if match is None or match.namespace != "explorer":
        return {"nav_section": ""}
    if match.url_name in CANDIDATE_URL_NAMES:
        return {"nav_section": match.kwargs.get("kind", "")}
    section = NAV_SECTIONS.get(match.url_name, "")
    return {"nav_section": section}
