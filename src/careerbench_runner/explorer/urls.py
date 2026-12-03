"""URL routes for the Synthetic Eval Explorer."""
from __future__ import annotations

from django.urls import path
from django.views.generic import RedirectView

from careerbench_runner.explorer import bench_views, setup_views, views

app_name = "explorer"

urlpatterns = [
    path("", views.home, name="home"),
    path("start/", bench_views.start_here, name="start_here"),
    path("bench/evals/", bench_views.bench_evals, name="bench_evals"),
    path("bench/evals/<str:slug>/", bench_views.bench_eval, name="bench_eval"),
    path("bench/dynamic-evals/", bench_views.bench_dynamic_evals, name="bench_dynamic_evals"),
    path("bench/personas/", bench_views.bench_personas, name="bench_personas"),
    path("bench/personas/<str:slug>/", bench_views.bench_persona, name="bench_persona"),
    path("bench/goals/", bench_views.bench_goals, name="bench_goals"),
    path("bench/coverage/", bench_views.bench_coverage, name="bench_coverage"),
    path("bench/goals/<str:slug>/", bench_views.bench_goal, name="bench_goal"),
    path("bench/candidates/<str:kind>/", bench_views.bench_candidates, name="bench_candidates"),
    path("bench/candidates/<str:kind>/<str:slug>/", bench_views.bench_candidate, name="bench_candidate"),
    path("setup/", setup_views.setup, name="setup"),
    path("settings/", setup_views.settings_page, name="settings"),
    path("runs/", views.runs_list, name="runs_list"),
    path("evaluations/new/", views.evaluation_new, name="evaluation_new"),
    path("jobs/", views.jobs_list, name="jobs_list"),
    path("jobs/new/", views.job_new, name="job_new"),
    path("jobs/<uuid:job_uuid>/", views.job_detail, name="job_detail"),
    path("jobs/<uuid:job_uuid>/progress/", views.job_progress, name="job_progress"),
    path("jobs/<uuid:job_uuid>/resume/", views.job_resume, name="job_resume"),
    path("jobs/<uuid:job_uuid>/export.json", views.job_export, name="job_export"),
    path("targets/", views.targets_list, name="targets_list"),
    path("targets/new/", RedirectView.as_view(pattern_name="explorer:targets_list"), name="target_new"),
    path("targets/test-message/", views.target_test_message, name="target_test_message"),
    path(
        "jobs/<uuid:job_uuid>/conversation/<uuid:transcript_uuid>/",
        views.job_conversation,
        name="job_conversation",
    ),
    path("compare/", views.compare, name="compare"),
    path("compare/conversation/", views.compare_conversation, name="compare_conversation"),
    path("runs/<uuid:run_uuid>/", views.run_detail, name="run_detail"),
    path("runs/<uuid:run_uuid>/overview/", views.run_overview, name="run_overview"),
    path("runs/<uuid:run_uuid>/export.csv", views.run_export_csv, name="run_export_csv"),
    path(
        "runs/<uuid:run_uuid>/compare-picker/",
        views.compare_picker,
        name="compare_picker",
    ),
    path("runs/<uuid:run_uuid>/progress/", views.run_progress, name="run_progress"),
    path("runs/<uuid:run_uuid>/grid/", views.grid, name="grid"),
    path(
        "runs/<uuid:run_uuid>/axis/<str:kind>/<uuid:axis_id>/",
        views.axis_prompt,
        name="axis_prompt",
    ),
    path("runs/<uuid:run_uuid>/evals/", views.evals, name="evals"),
    path(
        "runs/<uuid:run_uuid>/evals/<uuid:eval_id>/",
        views.eval_definition,
        name="eval_definition",
    ),
    path(
        "runs/<uuid:run_uuid>/evals/<uuid:eval_id>/steps/",
        views.eval_steps,
        name="eval_steps",
    ),
    path(
        "runs/<uuid:run_uuid>/conversation/<uuid:transcript_uuid>/",
        views.conversation,
        name="conversation",
    ),
    path(
        "runs/<uuid:run_uuid>/conversation/<uuid:transcript_uuid>/evals/<uuid:eval_id>/",
        views.eval_result,
        name="eval_result",
    ),
]
