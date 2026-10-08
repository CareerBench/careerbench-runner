"""The persona runs at the effort stored on its job, on either provider."""
from __future__ import annotations

from django.test import SimpleTestCase, override_settings

from careerbench_runner.conversation.persona import PersonaAgent
from careerbench_runner.llm.factory import create_llm_client

SETTINGS = dict(
    ANTHROPIC_API_KEY="test",
    OPENROUTER_API_KEY="or-test",
    ANTHROPIC_THINKING_TYPE="adaptive",
    ANTHROPIC_THINKING_EFFORT="high",
)


@override_settings(**SETTINGS)
class PersonaEffortTests(SimpleTestCase):
    def test_anthropic_thinks_at_the_given_effort_or_not_at_all(self) -> None:
        low = create_llm_client("anthropic", thinking_effort="low")
        self.assertEqual((low.thinking_type, low.thinking_effort), ("adaptive", "low"))
        self.assertEqual(create_llm_client("anthropic", thinking_effort="none").thinking_type, "disabled")

    def test_openrouter_reasons_at_the_given_effort_or_not_at_all(self) -> None:
        self.assertEqual(create_llm_client("openrouter", thinking_effort="medium").reasoning_effort, "medium")
        self.assertIsNone(create_llm_client("openrouter", thinking_effort="none").reasoning_effort)
        self.assertEqual(create_llm_client("openrouter").reasoning_effort, "high", "omitted: the settings")

    def test_the_persona_builds_its_client_from_the_stored_effort(self) -> None:
        for provider, model in (("anthropic", "claude-test"), ("openrouter", "vendor/model")):
            with self.subTest(provider=provider):
                snapshot = {"provider": provider, "model_identifier": model, "temperature": 0.7, "effort": "none"}
                agent = PersonaAgent(script="A learner.", persona_llm=snapshot)
                if provider == "anthropic":
                    self.assertEqual(agent.llm_client.thinking_type, "disabled")
                else:
                    self.assertIsNone(agent.llm_client.reasoning_effort)

    def test_a_snapshot_from_before_effort_existed_follows_the_settings(self) -> None:
        snapshot = {"provider": "anthropic", "model_identifier": "claude-test", "temperature": 0.7}
        client = PersonaAgent(script="A learner.", persona_llm=snapshot).llm_client
        self.assertEqual((client.thinking_type, client.thinking_effort), ("adaptive", "high"))
