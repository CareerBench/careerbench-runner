"""Which header nav pill is the current page, from the resolved URL name."""
from __future__ import annotations

from django.http import HttpRequest

# A run's grid and evals tabs belong to Evaluations, not to the Evals explorer.
NAV_SECTIONS = {
    "bench_evals": "evals",
    "bench_eval": "evals",
    "bench_personas": "personas",
    "bench_persona": "personas",
    "bench_goals": "goals",
    "bench_goal": "goals",
    "targets_list": "targets",
    "target_new": "targets",
    "job_new": "synthetic",
    "jobs_list": "synthetic",
    "job_detail": "synthetic",
    "job_conversation": "synthetic",
    "job_resume": "synthetic",
    "evaluation_new": "evaluations",
    "runs_list": "evaluations",
    "run_detail": "evaluations",
    "grid": "evaluations",
    "evals": "evaluations",
    "conversation": "evaluations",
    "compare": "evaluations",
    "compare_conversation": "evaluations",
    "settings": "settings",
}


def navigation(request: HttpRequest) -> dict[str, str]:
    match = request.resolver_match
    if match is None or match.namespace != "explorer":
        return {"nav_section": ""}
    section = NAV_SECTIONS.get(match.url_name, "")
    return {"nav_section": section}
