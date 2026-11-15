"""Browsable documentation at /docs/."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.http import FileResponse, Http404, HttpRequest
from django.urls import reverse
from django.views.generic import TemplateView, View

from careerbench_runner.docs.library import DocsLibrary


@lru_cache(maxsize=1)
def library() -> DocsLibrary:
    return DocsLibrary([Path(root) for root in settings.DOCS_ROOTS])


class DocsAccessMixin:
    """Staff only, like the Explorer, unless DOCS_PUBLIC makes the docs open."""

    def dispatch(self, request: HttpRequest, *args, **kwargs):
        if not settings.DOCS_PUBLIC and not is_staff(request):
            return self.login_redirect(request)
        return super().dispatch(request, *args, **kwargs)

    @staticmethod
    def login_redirect(request: HttpRequest):
        return redirect_to_login(request.get_full_path(), login_url=reverse("admin:login"))


def is_staff(request: HttpRequest) -> bool:
    user = request.user
    return bool(user.is_active and user.is_staff)


class DocsContextMixin:
    def docs_context(self, **extra) -> dict:
        lib = library()
        visible = lib.sections_for(staff=is_staff(self.request))
        return {
            "sections": tuple(s for s in visible if not s.internal),
            "internal_sections": tuple(s for s in visible if s.internal),
            "highlight_css": lib.highlight_css(),
            "excalidraw_cdn": settings.DOCS_EXCALIDRAW_CDN,
            **extra,
        }


class PageView(DocsAccessMixin, DocsContextMixin, TemplateView):
    template_name = "docs/page.html"

    def get(self, request: HttpRequest, *args, **kwargs):
        page = library().page(kwargs.get("slug", "index").strip("/"))
        if page is not None and page.internal and not is_staff(request):
            return self.login_redirect(request)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        slug = kwargs.get("slug", "index").strip("/")
        page = library().page(slug)
        if page is None or not page.file.is_file():
            raise Http404(f"No documentation page {slug!r}")
        rendered = library().render(page)
        return super().get_context_data(**self.docs_context(page=page, rendered=rendered, current=page.slug))


def _internal_diagram_block(request: HttpRequest, name: str):
    """Login redirect when this diagram is embedded only from internal sections."""
    if library().diagram_staff_only(name) and not is_staff(request):
        return DocsAccessMixin.login_redirect(request)
    return None


class DiagramView(DocsAccessMixin, DocsContextMixin, TemplateView):
    template_name = "docs/diagram.html"

    def get(self, request: HttpRequest, *args, **kwargs):
        name = kwargs["name"]
        if library().diagram(name) is None:
            raise Http404(f"No diagram {name!r}")
        blocked = _internal_diagram_block(request, name)
        if blocked is not None:
            return blocked
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        name = kwargs["name"]
        return super().get_context_data(**self.docs_context(name=name, current=None))


class DiagramFileView(DocsAccessMixin, View):
    """The raw .excalidraw scene the browser-side viewer renders."""

    def get(self, request: HttpRequest, name: str):
        path = library().diagram(name)
        if path is None:
            raise Http404(f"No diagram {name!r}")
        blocked = _internal_diagram_block(request, name)
        if blocked is not None:
            return blocked
        return FileResponse(path.open("rb"), content_type="application/json")


class OawAssetView(DocsAccessMixin, View):
    """Opportunity@Work study PDFs under ``docs/oaw/``."""

    def get(self, request: HttpRequest, name: str):
        path = library().oaw_asset(name)
        if path is None:
            raise Http404(f"No Opportunity@Work asset {name!r}")
        return FileResponse(path.open("rb"), content_type="application/pdf", filename=name)
