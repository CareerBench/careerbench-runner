"""Tests for shared admin helpers."""
from __future__ import annotations

from django.test import SimpleTestCase

from careerbench_runner.core.admin import get_search_help_text


class SearchHelpTextTests(SimpleTestCase):
    def test_formats_search_fields(self) -> None:
        text = get_search_help_text(
            ["uuid", "synthetic_job__name", "eval_run__uuid"]
        )
        self.assertEqual(
            text,
            "Searchable fields are: UUID | Synthetic Job Name | Eval Run UUID",
        )
