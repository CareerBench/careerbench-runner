"""The docs library and views against a temporary docs root."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import Client, SimpleTestCase, TestCase, override_settings

from careerbench_runner.docs import views
from careerbench_runner.docs.library import DocsLibrary

NAV = """
sections:
  - title: Start
    pages:
      - {slug: index, title: Home, file: index.md}
      - {slug: concepts/targets, title: Targets, file: concepts/targets.md}
  - title: Ops notes
    internal: true
    pages:
      - {slug: internal/runbook, title: Runbook, file: internal/runbook.md}
"""


def make_root() -> Path:
    root = Path(tempfile.mkdtemp())
    (root / "concepts").mkdir()
    (root / "internal").mkdir()
    (root / "diagrams").mkdir()
    (root / "internal" / "runbook.md").write_text("# Runbook\n\nAccount numbers and such.\n")
    (root / "nav.yaml").write_text(NAV)
    (root / "index.md").write_text("# Home\n\nSee [targets](concepts/targets.md#kinds).\n\n```excalidraw\narch\n```\n")
    (root / "concepts" / "targets.md").write_text("# Targets\n\n## Kinds\n\n```python\nx = 1\n```\n")
    (root / "diagrams" / "arch.excalidraw").write_text(json.dumps({"type": "excalidraw", "elements": []}))
    return root


class LibraryTests(SimpleTestCase):
    def setUp(self) -> None:
        self.lib = DocsLibrary(make_root())

    def test_nav_and_pages(self) -> None:
        self.assertEqual([s.title for s in self.lib.sections], ["Start", "Ops notes"])
        self.assertEqual([s.title for s in self.lib.sections_for(staff=False)], ["Start"])
        self.assertTrue(self.lib.page("internal/runbook").internal)
        self.assertFalse(self.lib.page("index").internal)
        self.assertEqual(self.lib.page("").slug, "index")
        self.assertEqual(self.lib.page("concepts/targets").title, "Targets")
        self.assertIsNone(self.lib.page("nope"))

    def test_render_rewrites_md_links_and_embeds_diagrams(self) -> None:
        rendered = self.lib.render(self.lib.page("index"))
        self.assertIn('href="/docs/concepts/targets/#kinds"', rendered.html)
        self.assertIn('data-scene="/docs/diagrams/arch.excalidraw"', rendered.html)
        self.assertIn("Open arch full screen", rendered.html)

    def test_code_is_highlighted_and_toc_built(self) -> None:
        rendered = self.lib.render(self.lib.page("concepts/targets"))
        self.assertIn('class="highlight"', rendered.html)
        self.assertIn("Kinds", rendered.toc)

    def test_diagram_lookup_rejects_paths(self) -> None:
        self.assertIsNotNone(self.lib.diagram("arch"))
        self.assertIsNone(self.lib.diagram("../nav"))
        self.assertEqual(self.lib.diagrams(), ["arch"])

    def test_oaw_asset_lookup(self) -> None:
        oaw = Path(self.lib.root) / "oaw"
        oaw.mkdir()
        (oaw / "navigating-with-the-stars.pdf").write_bytes(b"%PDF-1.4 test")
        self.assertEqual(
            self.lib.oaw_asset("navigating-with-the-stars.pdf"),
            oaw / "navigating-with-the-stars.pdf",
        )
        self.assertIsNone(self.lib.oaw_asset("../nav.yaml"))
        self.assertIsNone(self.lib.oaw_asset("not-a-pdf.txt"))
        self.assertIsNone(self.lib.oaw_asset("missing.pdf"))


class MultiRootTests(SimpleTestCase):
    """A second root adds its sections beneath the first's; its pages and diagrams resolve."""

    def setUp(self) -> None:
        self.first = make_root()
        self.second = Path(tempfile.mkdtemp())
        (self.second / "diagrams").mkdir()
        (self.second / "nav.yaml").write_text(
            "sections:\n  - title: Extra\n    internal: true\n    pages:\n"
            "      - {slug: extra/loop, title: Loop, file: loop.md}\n"
        )
        (self.second / "loop.md").write_text("# Loop\n\nBack to [home](../index.md).\n\n```excalidraw\nloop\n```\n")
        (self.second / "diagrams" / "loop.excalidraw").write_text(json.dumps({"type": "excalidraw", "elements": []}))
        self.lib = DocsLibrary([self.first, self.second])

    def test_navs_merge_in_order_and_files_resolve_against_their_root(self) -> None:
        self.assertEqual([s.title for s in self.lib.sections], ["Start", "Ops notes", "Extra"])
        page = self.lib.page("extra/loop")
        self.assertEqual(page.file, (self.second / "loop.md").resolve())
        self.assertTrue(page.internal)
        rendered = self.lib.render(page)
        self.assertIn("Loop", rendered.html)
        self.assertIn('data-scene="/docs/diagrams/loop.excalidraw"', rendered.html)
        self.assertEqual(self.lib.diagrams(), ["arch", "loop"])
        self.assertEqual(self.lib.diagram("loop"), self.second / "diagrams" / "loop.excalidraw")
        self.assertEqual(self.lib.root, self.first)

    def test_a_root_without_a_nav_adds_nothing(self) -> None:
        lib = DocsLibrary([self.first, Path(tempfile.mkdtemp())])
        self.assertEqual([s.title for s in lib.sections], ["Start", "Ops notes"])


class ViewTests(TestCase):
    def setUp(self) -> None:
        views.library.cache_clear()
        self.root = make_root()
        User = get_user_model()
        self.staff = User.objects.create_user("staff@example.com", password="pw", is_staff=True)

    def tearDown(self) -> None:
        views.library.cache_clear()

    def test_staff_gate_by_default(self) -> None:
        with override_settings(DOCS_ROOTS=[str(self.root)], DOCS_PUBLIC=False):
            resp = Client().get("/docs/")
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/admin/login/", resp["Location"])
            client = Client()
            client.force_login(self.staff)
            resp = client.get("/docs/")
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "Home")

    def test_public_when_configured(self) -> None:
        with override_settings(DOCS_ROOTS=[str(self.root)], DOCS_PUBLIC=True):
            resp = Client().get("/docs/concepts/targets/")
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "Kinds")
            self.assertEqual(Client().get("/docs/missing/").status_code, 404)

    def test_internal_sections_stay_staff_only_when_public(self) -> None:
        with override_settings(DOCS_ROOTS=[str(self.root)], DOCS_PUBLIC=True):
            anonymous = Client().get("/docs/")
            self.assertContains(anonymous, "Targets")
            self.assertNotContains(anonymous, "Runbook")
            self.assertNotContains(anonymous, "internal-divider")
            resp = Client().get("/docs/internal/runbook/")
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/admin/login/", resp["Location"])

            client = Client()
            client.force_login(self.staff)
            staff_home = client.get("/docs/")
            self.assertContains(staff_home, "internal-divider")
            self.assertContains(staff_home, "Runbook")
            self.assertEqual(client.get("/docs/internal/runbook/").status_code, 200)

    def test_diagram_page_uses_the_wide_layout(self) -> None:
        with override_settings(DOCS_ROOTS=[str(self.root)], DOCS_PUBLIC=True):
            resp = Client().get("/docs/diagrams/arch/")
            self.assertContains(resp, 'class="layout wide"')
            self.assertNotContains(Client().get("/docs/"), 'class="layout wide"')

    def test_diagram_file_and_viewer(self) -> None:
        with override_settings(DOCS_ROOTS=[str(self.root)], DOCS_PUBLIC=True):
            resp = Client().get("/docs/diagrams/arch.excalidraw")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp["Content-Type"], "application/json")
            resp = Client().get("/docs/diagrams/arch/")
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'data-scene="/docs/diagrams/arch.excalidraw"')
            self.assertEqual(Client().get("/docs/diagrams/nope/").status_code, 404)

    def test_oaw_pdf_asset(self) -> None:
        oaw = self.root / "oaw"
        oaw.mkdir()
        (oaw / "navigating-with-the-stars.pdf").write_bytes(b"%PDF-1.4 test")
        with override_settings(DOCS_ROOTS=[str(self.root)], DOCS_PUBLIC=True):
            resp = Client().get("/docs/oaw/navigating-with-the-stars.pdf")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp["Content-Type"], "application/pdf")
            self.assertEqual(Client().get("/docs/oaw/missing.pdf").status_code, 404)
            # Only *.pdf names reach the asset view.
            self.assertEqual(Client().get("/docs/oaw/nav.yaml").status_code, 404)
            # A "../" path doesn't match the oaw route, so APPEND_SLASH redirects it to the
            # page view, which only serves known pages. It must end in a 404, not a file.
            resp = Client().get("/docs/oaw/../nav.yaml", follow=True)
            self.assertEqual(resp.status_code, 404)
            self.assertNotIn(b"sections", resp.content)

    def test_internal_diagram_stays_staff_only_when_public(self) -> None:
        (self.root / "diagrams" / "secret.excalidraw").write_text(
            json.dumps({"type": "excalidraw", "elements": []})
        )
        (self.root / "internal" / "runbook.md").write_text(
            "# Runbook\n\n```excalidraw\nsecret\n```\n"
        )
        with override_settings(DOCS_ROOTS=[str(self.root)], DOCS_PUBLIC=True):
            anonymous = Client()
            file_resp = anonymous.get("/docs/diagrams/secret.excalidraw")
            page_resp = anonymous.get("/docs/diagrams/secret/")
            self.assertEqual(file_resp.status_code, 302)
            self.assertEqual(page_resp.status_code, 302)
            self.assertIn("/admin/login/", file_resp["Location"])
            self.assertEqual(anonymous.get("/docs/diagrams/arch.excalidraw").status_code, 200)
            staff = Client()
            staff.force_login(self.staff)
            self.assertEqual(staff.get("/docs/diagrams/secret.excalidraw").status_code, 200)
            self.assertEqual(staff.get("/docs/diagrams/secret/").status_code, 200)
