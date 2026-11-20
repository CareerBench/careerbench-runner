"""A transcript with existing messages continues instead of starting over.

Re-dispatching a completed-and-reset transcript (status back to pending,
messages kept) must append turns after the existing ones and keep the cost
already accumulated on the row.
"""
from __future__ import annotations

import uuid

from asgiref.sync import async_to_sync
from django.test import TestCase, override_settings

from careerbench_runner.content.models import Persona
from careerbench_runner.conversation.errors import OrchestrationError
from careerbench_runner.conversation.runner import ConversationRunner
from careerbench_runner.jobs.enums import MessageRole, TranscriptStatus
from careerbench_runner.jobs.models import Message, SyntheticJob, Transcript
from careerbench_runner.llm.usage import LLMUsage
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.protocol import AdvisorError, AdvisorTurn, TargetSession


class CostReportingSession(TargetSession):
    """A session that reports its own cost, like the Agent SDK does."""

    def __init__(self, cost_per_turn: float | None) -> None:
        self.cost_per_turn = cost_per_turn
        self.prompts: list[str] = []

    async def open(self) -> None:
        return None

    async def send_learner_message(self, learner_message: str) -> AdvisorTurn:
        self.prompts.append(learner_message)
        return AdvisorTurn(
            advisor_text=f"Reply to: {learner_message}",
            learner_message_uuid=str(uuid.uuid4()),
            advisor_message_uuid=str(uuid.uuid4()),
            cost_usd=self.cost_per_turn,
        )

    async def close(self) -> None:
        return None


class FailsOnSecondTurnSession(CostReportingSession):
    async def send_learner_message(self, learner_message: str) -> AdvisorTurn:
        if self.prompts:
            raise AdvisorError("advisor went away")
        return await super().send_learner_message(learner_message)


class NeverSatisfiedPersonaLLM:
    """Keeps asking, so only the message cap can end the conversation."""

    provider = "fake"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def generate_completion(self, prompt, model, temperature):
        self.prompts.append(prompt)
        return "one more question", LLMUsage(input_tokens=50, output_tokens=10)

    async def aclose(self) -> None:
        return None


@override_settings(MAX_MESSAGES_PER_TRANSCRIPT=4)
class ContinuationTests(TestCase):
    def setUp(self) -> None:
        self.persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        target = Target.objects.create(name="echo", interface="echo", url="http://echo.test")
        self.job = SyntheticJob.objects.create(name="j", target=target)

    def _capped_transcript(self) -> Transcript:
        """Two messages already on the row, as if a lower cap ended the chat."""
        transcript = Transcript.objects.create(
            parent_job=self.job,
            persona=self.persona,
            status=TranscriptStatus.PENDING,
            total_cost=2.0,
            message_count=2,
        )
        Message.objects.create(
            transcript=transcript, type=MessageRole.LEARNER, text_content="Hi", sequence_number=0
        )
        Message.objects.create(
            transcript=transcript, type=MessageRole.ADVISOR, text_content="Hello!", sequence_number=1
        )
        return transcript

    def test_continued_transcript_appends_turns_and_accumulates_cost(self) -> None:
        transcript = self._capped_transcript()
        session = CostReportingSession(cost_per_turn=0.5)
        runner = ConversationRunner(transcript, session=session, llm_client=NeverSatisfiedPersonaLLM())

        async_to_sync(runner.run)()

        transcript.refresh_from_db()
        self.assertEqual(transcript.status, TranscriptStatus.COMPLETED)
        self.assertEqual(transcript.completion_reason, "max_messages")
        self.assertEqual(transcript.message_count, 4)
        messages = list(Message.objects.filter(transcript=transcript).order_by("sequence_number"))
        self.assertEqual([m.sequence_number for m in messages], [0, 1, 2, 3])
        self.assertEqual(messages[0].text_content, "Hi")  # originals untouched
        # The persona saw the prior conversation, not a blank slate.
        self.assertIn("Hello!", runner.llm_client.prompts[0])
        # 2.0 from the first run + 0.5 from the continued turn.
        self.assertAlmostEqual(transcript.total_cost, 2.5)
        self.assertEqual(transcript.persona_prompt_tokens, 50)
        self.assertEqual(transcript.persona_completion_tokens, 10)

    def test_fresh_transcript_cost_is_just_the_session_cost(self) -> None:
        transcript = Transcript.objects.create(
            parent_job=self.job, persona=self.persona, status=TranscriptStatus.PENDING
        )
        session = CostReportingSession(cost_per_turn=0.5)
        runner = ConversationRunner(transcript, session=session, llm_client=NeverSatisfiedPersonaLLM())

        async_to_sync(runner.run)()

        transcript.refresh_from_db()
        self.assertEqual(transcript.status, TranscriptStatus.COMPLETED)
        self.assertAlmostEqual(transcript.total_cost, 1.0)  # two turns to hit the cap of 4
        # Two persona calls to fill the remaining slots under a cap of 4.
        self.assertEqual(transcript.persona_prompt_tokens, 100)
        self.assertEqual(transcript.persona_completion_tokens, 20)

    def run_fresh_transcript(self, job: SyntheticJob, cost_per_turn: float | None) -> Transcript:
        transcript = Transcript.objects.create(parent_job=job, persona=self.persona, status=TranscriptStatus.PENDING)
        session = CostReportingSession(cost_per_turn=cost_per_turn)
        runner = ConversationRunner(transcript, session=session, llm_client=NeverSatisfiedPersonaLLM())
        async_to_sync(runner.run)()
        transcript.refresh_from_db()
        return transcript

    def test_real_coach_reporting_zero_or_nothing_is_unknown_not_free(self) -> None:
        target = Target.objects.create(name="coach", interface="openrouter", url="http://coach.test")
        job = SyntheticJob.objects.create(name="real", target=target)

        for cost_per_turn in (None, 0.0):
            transcript = self.run_fresh_transcript(job, cost_per_turn)
            self.assertEqual(transcript.status, TranscriptStatus.COMPLETED)
            self.assertIsNone(transcript.total_cost)

    def test_echo_coach_that_reports_nothing_is_free(self) -> None:
        transcript = self.run_fresh_transcript(self.job, cost_per_turn=None)

        self.assertEqual(transcript.total_cost, 0.0)

    def test_a_conversation_that_fails_partway_keeps_its_learner_usage(self) -> None:
        transcript = Transcript.objects.create(parent_job=self.job, persona=self.persona, status=TranscriptStatus.PENDING)
        session = FailsOnSecondTurnSession(cost_per_turn=0.5)
        runner = ConversationRunner(transcript, session=session, llm_client=NeverSatisfiedPersonaLLM())

        with self.assertRaises(OrchestrationError):
            async_to_sync(runner.run)()

        transcript.refresh_from_db()
        self.assertEqual(transcript.status, TranscriptStatus.FAILED)
        # Two learner turns ran before the advisor failed on the second.
        self.assertEqual(transcript.persona_prompt_tokens, 100)
        self.assertEqual(transcript.persona_completion_tokens, 20)
        self.assertIsNotNone(transcript.persona_total_cost)

    def test_continuing_a_transcript_with_unknown_learner_cost_does_not_crash(self) -> None:
        transcript = self._capped_transcript()
        Transcript.objects.filter(pk=transcript.pk).update(persona_total_cost=None)
        transcript.refresh_from_db()
        session = CostReportingSession(cost_per_turn=0.5)
        runner = ConversationRunner(transcript, session=session, llm_client=NeverSatisfiedPersonaLLM())

        async_to_sync(runner.run)()

        transcript.refresh_from_db()
        self.assertEqual(transcript.status, TranscriptStatus.COMPLETED)
        self.assertIsNotNone(transcript.persona_total_cost)
