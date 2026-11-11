"""The conversation page's lines for the MCP tool calls behind a result."""
from __future__ import annotations

from types import SimpleNamespace

from django.test import SimpleTestCase

from careerbench_runner.explorer.queries import tool_call_views

CALL = {"server": "occupation_reference", "tool": "find_occupation", "input": {"query": "biologist"}, "result": "OC-05", "is_error": False}


class ExplorerViewTests(SimpleTestCase):
    def test_gate_calls_come_before_judge_calls_cut_to_a_line(self) -> None:
        failed = {**CALL, "tool": "related_occupations", "result": "y" * 500, "is_error": True}
        row = SimpleNamespace(applicability_tool_calls=[CALL], tool_calls=[failed])
        views = tool_call_views(row)
        self.assertEqual([(v.stage, v.tool, v.is_error) for v in views], [("gate", "find_occupation", False), ("judge", "related_occupations", True)])
        self.assertEqual(views[0].args, '{"query": "biologist"}')
        self.assertEqual(len(views[1].result), 160)
