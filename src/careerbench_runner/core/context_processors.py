"""Template context shared by every server-rendered page."""
from __future__ import annotations

from django.conf import settings
from django.http import HttpRequest


def project(request: HttpRequest) -> dict[str, str]:
    """``project_name``: the deployment's display name (``PROJECT_NAME``).

    ``explorer_name``: the Explorer's name in browser tab titles (``EXPLORER_NAME``).
    """
    return {"project_name": settings.PROJECT_NAME, "explorer_name": settings.EXPLORER_NAME}
