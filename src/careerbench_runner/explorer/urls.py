"""URL routes for the Synthetic Eval Explorer."""
from __future__ import annotations

from django.urls import path
from django.views.generic import RedirectView

from careerbench_runner.explorer import setup_views, views

app_name = "explorer"

urlpatterns = [
    path("", RedirectView.as_view(pattern_name="explorer:jobs_list"), name="home"),
    path("setup/", setup_views.setup, name="setup"),
    path("settings/", setup_views.settings_page, name="settings"),
    path("runs/", views.runs_list, name="runs_list"),
    path("jobs/", views.jobs_list, name="jobs_list"),
    path("jobs/new/", views.job_new, name="job_new"),
    path("jobs/<uuid:job_uuid>/", views.job_detail, name="job_detail"),
    path("jobs/<uuid:job_uuid>/resume/", views.job_resume, name="job_resume"),
    path("jobs/<uuid:job_uuid>/export.json", views.job_export, name="job_export"),
    path("targets/", views.targets_list, name="targets_list"),
    path("targets/new/", views.target_new, name="target_new"),
    path(
        "jobs/<uuid:job_uuid>/conversation/<uuid:transcript_uuid>/",
        views.job_conversation,
        name="job_conversation",
    ),
    path("compare/", views.compare, name="compare"),
    path("compare/conversation/", views.compare_conversation, name="compare_conversation"),
    path("runs/<uuid:run_uuid>/", views.run_detail, name="run_detail"),
    path(
        "runs/<uuid:run_uuid>/compare-picker/",
        views.compare_picker,
        name="compare_picker",
    ),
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
        "runs/<uuid:run_uuid>/conversation/<uuid:transcript_uuid>/",
        views.conversation,
        name="conversation",
    ),
]
