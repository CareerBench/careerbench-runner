"""manage.py provider_limits: which models it probes and how it reads the headers."""
from __future__ import annotations

from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase, override_settings

from careerbench_runner.core.management.commands.provider_limits import configured_models, summarize


@override_settings(
    PERSONA_LLM_PROVIDER="anthropic",
    PERSONA_ROLEPLAYING_LLM="claude-s",
    APPLICABILITY_LLM_PROVIDER="anthropic",
    APPLICABILITY_LLM="claude-s",
    JUDGE_PANEL=[{"provider": "anthropic", "model_identifier": "claude-o"}, {"provider": "openai", "model_identifier": "gpt-x"}],
)
class ProviderLimitsTests(SimpleTestCase):
    def test_configured_models_are_deduplicated_and_sorted(self) -> None:
        self.assertEqual(
            configured_models(),
            [("anthropic", "claude-o"), ("anthropic", "claude-s"), ("openai", "gpt-x")],
        )

    def test_summarize_reads_both_header_families(self) -> None:
        anthropic = summarize(
            "anthropic",
            {
                "anthropic-ratelimit-requests-limit": "20000",
                "anthropic-ratelimit-requests-remaining": "19999",
                "anthropic-ratelimit-tokens-limit": "17250000",
                "anthropic-ratelimit-tokens-remaining": "17250000",
                "anthropic-ratelimit-input-tokens-limit": "15000000",
                "anthropic-ratelimit-input-tokens-remaining": "15000000",
                "anthropic-ratelimit-output-tokens-limit": "2250000",
                "anthropic-ratelimit-output-tokens-remaining": "2250000",
            },
        )
        self.assertEqual(anthropic["requests"], "20000 / 19999")
        self.assertIn("input 15000000 / 15000000", anthropic["detail"])

        openai = summarize("openai", {"x-ratelimit-limit-requests": "10000", "x-ratelimit-limit-tokens": "30000000"})
        self.assertEqual(openai["requests"], "10000 / -")
        self.assertEqual(openai["tokens"], "30000000 / -")

        openrouter = summarize("openrouter", {"x-generation-id": "gen-1"})
        self.assertEqual((openrouter["requests"], openrouter["tokens"]), ("-", "-"))

    def test_command_reports_a_failing_model_and_keeps_going(self) -> None:
        async def fake_fetch(provider, model):
            if model == "gpt-x":
                raise RuntimeError("invalid api key")
            return {"anthropic-ratelimit-requests-limit": "50", "anthropic-ratelimit-requests-remaining": "49"}

        out = StringIO()
        with patch("careerbench_runner.core.management.commands.provider_limits.fetch_headers", fake_fetch):
            call_command("provider_limits", stdout=out)
        text = out.getvalue()
        self.assertIn("50 / 49", text)
        self.assertIn("gpt-x", text)
        self.assertIn("invalid api key", text)
