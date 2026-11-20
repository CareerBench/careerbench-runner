"""The persona prompt carries the shared realism rules plus whatever the interface appends."""
from __future__ import annotations

from django.test import SimpleTestCase, override_settings

from careerbench_runner.llm.config import persona_snapshot_from_settings
from careerbench_runner.conversation.prompts import (
    DEFAULT_CHAT_END_TOKEN,
    PROMPT_RULESET_VERSION,
    PersonaPromptBuilder,
)

ADDENDUM = (
    "\n\n## Advisor UI conventions (read-only for you)"
    "\nSchema:\n```chiplist\n[options]\n```"
    '\n  {"Name": "Option title", "Description": "Description"}'
)


class PersonaPromptTests(SimpleTestCase):
    def setUp(self) -> None:
        self.builder = PersonaPromptBuilder()
        self.initial = self.builder.build_initial("Roy is a laid-off CNC operator.", "Decide about the certificate.")
        self.continuation = self.builder.build_continuation(
            "Roy is a laid-off CNC operator.",
            [
                {"type": "learner", "text_content": "is the cert worth it"},
                {"type": "advisor", "text_content": "Tell me about the program."},
            ],
            "Decide about the certificate.",
        )

    def test_persona_and_goal_sections_are_present_and_the_base_prompt_knows_no_ui(self) -> None:
        for prompt in (self.initial, self.continuation):
            self.assertIn("## Your Persona\nRoy is a laid-off CNC operator.", prompt)
            self.assertIn("## Your Conversation Goal\nDecide about the certificate.", prompt)
            self.assertNotIn("chiplist", prompt)

    def test_the_interface_addendum_follows_the_goal_section_verbatim(self) -> None:
        builder = PersonaPromptBuilder(addendum=ADDENDUM)
        initial = builder.build_initial("Roy.", "Decide.")
        continuation = builder.build_continuation("Roy.", [{"type": "learner", "text_content": "hi"}], "Decide.")
        for prompt in (initial, continuation):
            self.assertIn("## Your Conversation Goal\nDecide.\n\n## Advisor UI conventions", prompt)
            self.assertIn("```chiplist", prompt)
            self.assertIn('{"Name": "Option title"', prompt)  # braces are literal, not format placeholders
            self.assertNotIn("{{", prompt)
        self.assertIn("## Advisor UI conventions", self.continuation.replace(self.continuation, continuation))

    def test_rule_blocks_are_shared_by_both_turn_types(self) -> None:
        for prompt in (self.initial, self.continuation):
            self.assertIn("## How You Behave", prompt)
            self.assertIn("## How You Type", prompt)
            self.assertIn("## How You Leave", prompt)
            self.assertIn("**One paragraph, always.**", prompt)
            self.assertIn(f"end that message with the token {DEFAULT_CHAT_END_TOKEN}", prompt)
            self.assertIn("must NOT: summarise what you learned", prompt)

    def test_tidy_ending_wording_is_gone(self) -> None:
        for prompt in (self.initial, self.continuation):
            self.assertNotIn("satisfied with the guidance received", prompt)
            self.assertNotIn("conclude the conversation naturally", prompt)
            self.assertNotIn("Natural Conclusion", prompt)

    def test_first_turn_and_continuation_specific_instructions(self) -> None:
        self.assertIn("Your very first message must be about your goal", self.initial)
        self.assertNotIn("Current Conversation History", self.initial)
        self.assertIn("## Current Conversation History", self.continuation)
        self.assertIn("**You:** is the cert worth it", self.continuation)
        self.assertIn("**Advisor:** Tell me about the program.", self.continuation)
        self.assertIn("Reply ONLY as your persona, to the most recent message.", self.continuation)
        self.assertTrue(self.continuation.rstrip().endswith("Please provide your next response in this conversation:"))

    def test_no_unformatted_placeholders_remain(self) -> None:
        for prompt in (self.initial, self.continuation):
            self.assertNotIn("{chat_end_token}", prompt)
            self.assertNotIn("{persona_script}", prompt)
            self.assertNotIn("{completion_criteria}", prompt)

    @override_settings(PERSONA_LLM_PROVIDER="anthropic", PERSONA_ROLEPLAYING_LLM="m", PERSONA_TEMPERATURE=0.7)
    def test_job_snapshot_carries_the_ruleset_version(self) -> None:
        snapshot = persona_snapshot_from_settings()
        self.assertEqual(snapshot["prompt_ruleset"], PROMPT_RULESET_VERSION)
        self.assertEqual(snapshot["provider"], "anthropic")
        self.assertEqual(PROMPT_RULESET_VERSION, "1")

    def test_prompt_blocks_join_to_the_same_prompt_string(self) -> None:
        histories = [
            [],
            [{"type": "learner", "text_content": "hi"}],
            [
                {"type": "learner", "text_content": "is the cert worth it"},
                {"type": "advisor", "text_content": "Tell me about the program."},
            ],
            [
                {"type": "learner", "text_content": "a"},
                {"type": "advisor", "text_content": "b"},
                {"type": "learner", "text_content": ""},
                {"type": "advisor", "text_content": "   "},
                {"type": "learner", "text_content": "c"},
            ],
        ]
        for history in histories:
            with self.subTest(history=history):
                if history:
                    blocks = self.builder.build_continuation_blocks("Roy.", history, "Decide.")
                    joined = self.builder.build_continuation("Roy.", history, "Decide.")
                else:
                    blocks = self.builder.build_initial_blocks("Roy.", "Decide.")
                    joined = self.builder.build_initial("Roy.", "Decide.")
                self.assertEqual("".join(blocks), joined)
                for block in blocks:
                    self.assertTrue(block.strip(), repr(block))
