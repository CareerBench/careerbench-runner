"""Tests for advisor message display parsing."""
from __future__ import annotations

from django.test import SimpleTestCase

from careerbench_runner.explorer.message_display import display_text, parse_turn_segments


class MessageDisplayTests(SimpleTestCase):
    def test_display_text_is_the_stored_text(self) -> None:
        self.assertEqual(display_text("  Final reply\n"), "Final reply")
        self.assertEqual(display_text(None), "")

    def test_parses_chiplist_and_buttonlist(self) -> None:
        raw = (
            'Pick one:\n```chiplist\n["Yes", "No"]\n```\n'
            "```buttonlist\n"
            '[{"Name": "Go", "Description": "Start", "Activity": "x", '
            '"Activity Avatar Link": "https://example.com/a.svg"}]\n'
            "```"
        )
        segments = parse_turn_segments(raw)
        kinds = [s.kind for s in segments]
        self.assertEqual(kinds, ["text", "chiplist", "buttonlist"])
        self.assertEqual(segments[1].items, ["Yes", "No"])
        self.assertEqual(segments[2].items[0]["name"], "Go")

    def test_invalid_fence_falls_back_to_text(self) -> None:
        raw = "```chiplist\n[not-json\n```"
        segments = parse_turn_segments(raw)
        self.assertEqual(len(segments), 1)
        self.assertEqual(segments[0].kind, "text")

    def test_inline_markdown_is_escaped_then_styled(self) -> None:
        from careerbench_runner.explorer.message_display import render_inline_markdown

        html_out = render_inline_markdown('Try **this** & *that* <script>')
        self.assertIn("<strong>this</strong>", html_out)
        self.assertIn("<em>that</em>", html_out)
        self.assertIn("&amp;", html_out)
        self.assertNotIn("<script>", html_out)
