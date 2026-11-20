"""Migration 0015: learner cost that was never recorded becomes unknown instead of $0."""
from __future__ import annotations

import importlib

from django.apps import apps as django_apps
from django.test import TestCase

from careerbench_runner.content.models import Persona
from careerbench_runner.jobs.enums import MessageRole, TranscriptStatus
from careerbench_runner.jobs.models import Message, SyntheticJob, Transcript
from careerbench_runner.targets.models import Target

migration = importlib.import_module("careerbench_runner.jobs.migrations.0015_transcript_persona_cost_unknown")


def mark_unrecorded_learner_cost() -> None:
    migration.unrecorded_learner_cost_to_unknown(django_apps, None)


class UnrecordedLearnerCostTests(TestCase):
    def setUp(self) -> None:
        self.persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        target = Target.objects.create(name="echo", interface="echo", url="http://echo.test")
        self.job = SyntheticJob.objects.create(name="j", target=target)

    def transcript_with_learner_turn(self, status: str, **fields) -> Transcript:
        transcript = Transcript.objects.create(
            parent_job=self.job, persona=self.persona, status=status, **fields
        )
        Message.objects.create(
            transcript=transcript, type=MessageRole.LEARNER, text_content="Hi", sequence_number=0
        )
        return transcript

    def persona_cost_after_migration(self, transcript: Transcript) -> float | None:
        mark_unrecorded_learner_cost()
        transcript.refresh_from_db()
        return transcript.persona_total_cost

    def test_a_finished_conversation_with_no_learner_tokens_becomes_unknown(self) -> None:
        transcript = self.transcript_with_learner_turn(TranscriptStatus.COMPLETED, message_count=2)
        self.assertIsNone(self.persona_cost_after_migration(transcript))

    def test_a_failed_conversation_without_a_message_count_becomes_unknown(self) -> None:
        transcript = self.transcript_with_learner_turn(TranscriptStatus.FAILED, message_count=0)
        self.assertIsNone(self.persona_cost_after_migration(transcript))

    def test_recorded_learner_usage_is_left_alone(self) -> None:
        transcript = self.transcript_with_learner_turn(
            TranscriptStatus.COMPLETED, persona_prompt_tokens=1200, persona_total_cost=0.12
        )
        self.assertAlmostEqual(self.persona_cost_after_migration(transcript), 0.12)

    def test_an_unfinished_conversation_is_left_alone(self) -> None:
        transcript = self.transcript_with_learner_turn(TranscriptStatus.PENDING)
        self.assertEqual(self.persona_cost_after_migration(transcript), 0.0)

    def test_a_conversation_where_the_learner_never_spoke_is_left_alone(self) -> None:
        transcript = Transcript.objects.create(
            parent_job=self.job, persona=self.persona, status=TranscriptStatus.FAILED
        )
        self.assertEqual(self.persona_cost_after_migration(transcript), 0.0)

    def test_reversing_turns_unknown_back_into_zero(self) -> None:
        transcript = self.transcript_with_learner_turn(TranscriptStatus.COMPLETED)
        mark_unrecorded_learner_cost()
        migration.unknown_learner_cost_to_zero(django_apps, None)
        transcript.refresh_from_db()
        self.assertEqual(transcript.persona_total_cost, 0.0)
