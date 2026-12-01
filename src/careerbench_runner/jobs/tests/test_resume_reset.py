"""Resume clears advisor and persona metrics before re-dispatch."""
from __future__ import annotations

from django.test import TestCase

from careerbench_runner.content.models import Persona
from careerbench_runner.jobs.enums import TranscriptStatus
from careerbench_runner.jobs.models import SyntheticJob, Transcript
from careerbench_runner.jobs.services import JobResumeService
from careerbench_runner.targets.models import Target


class ResumeResetTests(TestCase):
    def setUp(self) -> None:
        self.persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        target = Target.objects.create(name="echo", interface="echo", url="http://echo.test")
        self.job = SyntheticJob.objects.create(name="j", target=target)

    def test_reset_clears_persona_and_advisor_metrics(self) -> None:
        transcript = Transcript.objects.create(
            parent_job=self.job,
            persona=self.persona,
            status=TranscriptStatus.FAILED,
            prompt_tokens=10,
            completion_tokens=5,
            cached_tokens=1,
            total_cost=0.02,
            persona_prompt_tokens=100,
            persona_completion_tokens=40,
            persona_cached_tokens=8,
            persona_reasoning_tokens=12,
            persona_total_cost=0.15,
            cache_write_tokens={"persona": {"5m": 12}, "advisor": {"5m": 4}},
            message_count=4,
        )

        JobResumeService._reset_transcript(transcript)
        transcript.refresh_from_db()

        self.assertEqual(transcript.status, TranscriptStatus.PENDING)
        self.assertEqual(transcript.prompt_tokens, 0)
        self.assertEqual(transcript.completion_tokens, 0)
        self.assertEqual(transcript.cached_tokens, 0)
        self.assertEqual(transcript.total_cost, 0.0)
        self.assertEqual(transcript.persona_prompt_tokens, 0)
        self.assertEqual(transcript.persona_completion_tokens, 0)
        self.assertEqual(transcript.persona_cached_tokens, 0)
        self.assertEqual(transcript.persona_reasoning_tokens, 0)
        self.assertEqual(transcript.persona_total_cost, 0.0)
        self.assertEqual(transcript.cache_write_tokens, {})
        self.assertEqual(transcript.message_count, 0)
