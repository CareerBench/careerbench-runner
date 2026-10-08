"""Retry-After parsing falls back on values the header cannot legally carry."""
from __future__ import annotations

from django.test import SimpleTestCase

from careerbench_runner.llm.retry import parse_retry_after


class ParseRetryAfterTests(SimpleTestCase):
    def test_delay_seconds(self) -> None:
        self.assertEqual(parse_retry_after("1.5"), 1.5)
        self.assertEqual(parse_retry_after("0"), 0.0)

    def test_negative_nan_and_inf_fall_back(self) -> None:
        self.assertIsNone(parse_retry_after("-1"))
        self.assertIsNone(parse_retry_after("nan"))
        self.assertIsNone(parse_retry_after("inf"))
        self.assertIsNone(parse_retry_after(None))
        self.assertIsNone(parse_retry_after("not-a-date"))
