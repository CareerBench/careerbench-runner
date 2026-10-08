"""Request middleware shared by every deployment."""
from __future__ import annotations

from django.http import JsonResponse

HEALTH_PATH = "/healthz"


class HealthCheckMiddleware:
    """Answer the load balancer's health check before host validation.

    Health checks often arrive with a ``Host`` that is not in ``ALLOWED_HOSTS``,
    which Django would reject with a 400 and mark the target unhealthy.
    Answering here, ahead of ``SecurityMiddleware``, keeps host validation strict
    for everything else and lets the check stay on plain HTTP when production
    redirects other traffic to HTTPS. Liveness only: no database round-trip, so
    a DB blip does not cycle tasks.
    """

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        if request.path == HEALTH_PATH:
            return JsonResponse({"ok": True})
        return self.get_response(request)
