"""The documentation library: Markdown pages and Excalidraw diagrams from folders.

Each root (``DOCS_ROOTS``; the repo's ``docs/`` by default) holds a ``nav.yaml``,
Markdown pages, ``diagrams/*.excalidraw``, and optional ``oaw/*.pdf`` assets.
The navs are merged in order, so a deployment that installs extra apps can add
their documentation beneath the product's by appending a folder. Pages render at
request time and are cached by file modification time, so the docs a deployment
serves always describe the code it runs, with no build step.

Markdown extras:

* a fenced block whose language is ``excalidraw`` embeds a diagram by name::

      ```excalidraw
      infra-architecture
      ```

* links to ``*.md`` files resolve to the page that file is registered as in
  ``nav.yaml`` (so pages can link each other the way editors preview them).
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

import markdown
import yaml
from django.urls import reverse
from pygments.formatters import HtmlFormatter

_EXCALIDRAW_FENCE = re.compile(r"```excalidraw\n\s*([A-Za-z0-9_-]+)\s*\n")


@dataclass(frozen=True)
class Page:
    slug: str
    title: str
    file: Path
    section: str
    internal: bool = False

    @property
    def url(self) -> str:
        return reverse("docs:index") if self.slug == "index" else reverse("docs:page", args=[self.slug])


@dataclass(frozen=True)
class Section:
    """A sidebar group. ``internal`` sections are the operating organisation's own
    notes (its accounts, its runbooks); they stay staff-only even when the docs
    are public, and public readers never see them listed."""

    title: str
    pages: tuple[Page, ...] = field(default_factory=tuple)
    internal: bool = False


@dataclass(frozen=True)
class Rendered:
    html: str
    toc: str
    title: str


class DocsLibrary:
    """Reads every root's ``nav.yaml`` and renders the pages they register."""

    EXCALIDRAW_FENCE = "excalidraw"

    def __init__(self, roots: Path | str | Iterable[Path | str]) -> None:
        if isinstance(roots, (str, Path)):
            roots = [roots]
        self.roots = tuple(Path(r) for r in roots)
        self._cache: dict[Path, tuple[float, Rendered]] = {}

    @property
    def root(self) -> Path:
        """The first root: the product's own docs."""
        return self.roots[0]

    # ── navigation ───────────────────────────────────────────────────────────

    @cached_property
    def sections(self) -> tuple[Section, ...]:
        sections: list[Section] = []
        for root in self.roots:
            nav_file = root / "nav.yaml"
            if not nav_file.exists():
                continue
            raw = yaml.safe_load(nav_file.read_text()) or {}
            for entry in raw.get("sections", []):
                internal = bool(entry.get("internal", False))
                pages = tuple(
                    Page(
                        slug=p["slug"],
                        title=p["title"],
                        file=(root / p["file"]).resolve(),
                        section=entry["title"],
                        internal=internal,
                    )
                    for p in entry.get("pages", [])
                )
                sections.append(Section(title=entry["title"], pages=pages, internal=internal))
        return tuple(sections)

    def sections_for(self, staff: bool) -> tuple[Section, ...]:
        """The sidebar a reader may see: internal sections only for staff."""
        return tuple(s for s in self.sections if staff or not s.internal)

    @cached_property
    def pages(self) -> dict[str, Page]:
        return {page.slug: page for section in self.sections for page in section.pages}

    @cached_property
    def _pages_by_file(self) -> dict[Path, Page]:
        return {page.file: page for page in self.pages.values()}

    def page(self, slug: str) -> Page | None:
        return self.pages.get(slug or "index")

    def diagram(self, name: str) -> Path | None:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            return None
        for root in self.roots:
            path = root / "diagrams" / f"{name}.excalidraw"
            if path.is_file():
                return path
        return None

    def diagram_staff_only(self, name: str) -> bool:
        """True when every page that embeds this diagram belongs to an internal section.

        A diagram with no embedding page stays public: the diagram routes are how
        a public page's full-screen view loads it. A diagram used by both kinds of
        page is public, because the public page already shows it.
        """
        owners = [page for page in self.pages.values() if name in self._diagram_names(page)]
        return bool(owners) and all(page.internal for page in owners)

    def _diagram_names(self, page: Page) -> set[str]:
        if not page.file.is_file():
            return set()
        return set(_EXCALIDRAW_FENCE.findall(page.file.read_text()))

    def diagrams(self) -> list[str]:
        names = {
            p.stem for root in self.roots if (root / "diagrams").is_dir() for p in (root / "diagrams").glob("*.excalidraw")
        }
        return sorted(names)

    def oaw_asset(self, name: str) -> Path | None:
        """A file under ``oaw/`` in a docs root (e.g. a STARs study PDF)."""
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.pdf", name):
            return None
        for root in self.roots:
            path = root / "oaw" / name
            if path.is_file():
                return path
        return None

    # ── rendering ────────────────────────────────────────────────────────────

    def render(self, page: Page) -> Rendered:
        mtime = page.file.stat().st_mtime
        cached = self._cache.get(page.file)
        if cached and cached[0] == mtime:
            return cached[1]
        rendered = self._render(page)
        self._cache[page.file] = (mtime, rendered)
        return rendered

    def _render(self, page: Page) -> Rendered:
        md = markdown.Markdown(
            extensions=[
                "toc",
                "tables",
                "admonition",
                "codehilite",
                "pymdownx.superfences",
                "pymdownx.tasklist",
                "pymdownx.details",
            ],
            extension_configs={
                "toc": {"toc_depth": "2-3", "permalink": "¶"},
                "codehilite": {"css_class": "highlight", "guess_lang": False},
                "pymdownx.superfences": {
                    "custom_fences": [
                        {"name": self.EXCALIDRAW_FENCE, "class": "excalidraw", "format": self._excalidraw_fence}
                    ]
                },
            },
        )
        html = md.convert(page.file.read_text())
        html = self._rewrite_links(html, page)
        return Rendered(html=html, toc=md.toc, title=page.title)

    def _excalidraw_fence(self, source: str, language: str, css_class: str, options, md, **kwargs) -> str:
        name = source.strip()
        scene = reverse("docs:diagram_file", args=[name])
        full = reverse("docs:diagram", args=[name])
        return (
            f'<figure class="diagram"><div class="excalidraw" data-scene="{scene}" data-name="{name}"></div>'
            f'<figcaption><a href="{full}">Open {name} full screen</a></figcaption></figure>'
        )

    _MD_LINK = re.compile(r'href="(?P<href>[^"#?]+\.md)(?P<rest>[#?][^"]*)?"')

    def _rewrite_links(self, html: str, page: Page) -> str:
        def replace(match: re.Match) -> str:
            href = match.group("href")
            if "://" in href:
                return match.group(0)
            target = (page.file.parent / href).resolve()
            linked = self._pages_by_file.get(target)
            if linked is None:
                return match.group(0)
            return f'href="{linked.url}{match.group("rest") or ""}"'

        return self._MD_LINK.sub(replace, html)

    @staticmethod
    def highlight_css() -> str:
        return HtmlFormatter(style="friendly").get_style_defs(".highlight")
