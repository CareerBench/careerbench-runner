"""Django Ninja API instance and router registration."""
from django.conf import settings
from django.utils.module_loading import import_string
from ninja import NinjaAPI

from careerbench_runner.core.auth import APIKeyAuth

api = NinjaAPI(
    title=settings.PROJECT_NAME,
    version="1.0.0",
    description=(
        "Runs the CareerBench bench against an advisor target: a persona LLM plays each "
        "learner for a few turns towards a goal, and an LLM judge panel scores every "
        "conversation against the evals. Targets are pluggable interfaces "
        "(`GET /api/targets/interfaces` lists this deployment's). A deployment can mount "
        "more routers through settings.API_ROUTERS. Authenticate with "
        "`Authorization: Api-Key <key>`."
    ),
    docs_url="/docs",
    openapi_url="/openapi.json",
    auth=APIKeyAuth(),
)

# Routers are settings so a deployment can add its own (settings.API_ROUTERS):
# CareerBench Runner lists content, targets, jobs, evals and compare; an extension
# appends its own (an optimisation loop, an organisation's reports, ...).
for dotted in settings.API_ROUTERS:
    api.add_router("", import_string(dotted))
