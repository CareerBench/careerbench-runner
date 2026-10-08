"""Content loader: goals without external refs load with a warning."""
from __future__ import annotations

import subprocess
import tempfile
import uuid
from pathlib import Path

from django.test import TestCase

from careerbench_runner.content.loader import ContentLoader
from careerbench_runner.content.models import GoalDefinition


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    )


class GoalLoaderTests(TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mapped_id, self.unmapped_id = uuid.uuid4(), uuid.uuid4()
        self.ref = uuid.uuid4()
        for slug, cid in (("mapped_goal", self.mapped_id), ("unmapped_goal", self.unmapped_id)):
            d = self.root / "goals" / slug
            d.mkdir(parents=True)
            (d / "goal.md").write_text(
                f"---\nid: {cid}\nname: {slug}\nstatus: published\n---\nDo the thing.\n"
            )
        self.map_path = self.root / "goal_refs.yaml"
        self.map_path.write_text(f"goals:\n  mapped_goal:\n    external_id: {self.ref}\n")
        _git(self.root, "init", "-q")
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", "content")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_no_map_configured_loads_every_goal_with_empty_refs(self) -> None:
        with self.settings(GOAL_REFS_PATH=""):
            result = ContentLoader(self.root).load()
        self.assertEqual(result.goals.errors, [])
        self.assertEqual(result.goals.created, 2)
        self.assertTrue(all(g.external_refs == {} for g in GoalDefinition.objects.all()))

    def test_configured_map_that_is_absent_is_an_error(self) -> None:
        with self.assertRaises(FileNotFoundError):
            ContentLoader(self.root, goal_map_path=self.root / "absent.yaml").load()

    def test_unmapped_published_goal_loads_with_warning(self) -> None:
        result = ContentLoader(self.root, goal_map_path=self.map_path).load()
        self.assertEqual(result.goals.errors, [])
        self.assertEqual(result.goals.created, 2)
        self.assertEqual(len(result.goals.warnings), 1)
        self.assertIn("unmapped_goal", result.goals.warnings[0])
        self.assertIn("no external refs", result.goals.warnings[0])
        mapped = GoalDefinition.objects.get(content_id=self.mapped_id)
        unmapped = GoalDefinition.objects.get(content_id=self.unmapped_id)
        self.assertEqual(mapped.external_refs, {"external_id": str(self.ref)})
        self.assertEqual(unmapped.external_refs, {})
        self.assertEqual(unmapped.status, "published")

    def test_a_map_only_change_updates_the_refs_of_unchanged_goals(self) -> None:
        ContentLoader(self.root, goal_map_path=self.map_path).load()
        new_ref = uuid.uuid4()
        self.map_path.write_text(f"goals:\n  mapped_goal:\n    external_id: {new_ref}\n")
        result = ContentLoader(self.root, goal_map_path=self.map_path).load()
        self.assertEqual((result.goals.updated, result.goals.skipped, result.goals.errors), (1, 1, []))
        mapped = GoalDefinition.objects.get(content_id=self.mapped_id)
        self.assertEqual(mapped.external_refs, {"external_id": str(new_ref)})
