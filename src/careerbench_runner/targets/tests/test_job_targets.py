"""Targets started for one dataset: the job waits for them, they go when it ends, a resume starts another."""
from __future__ import annotations

import uuid
from typing import ClassVar
from unittest.mock import patch

from django.test import TestCase

from careerbench_runner.content.models import GoalDefinition, Persona
from careerbench_runner.jobs.enums import JobStatus, TranscriptStatus
from careerbench_runner.jobs.models import SyntheticJob
from careerbench_runner.jobs.schemas import JobSubmissionSchema
from careerbench_runner.jobs.services import JobResumeService, JobStatusReconciler, JobSubmissionService
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.interfaces.echo.interface import EchoInterface
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.services import TargetService
from careerbench_runner.targets.testing import temporary_interface

DISPATCH = "careerbench_runner.jobs.services.JobDispatcher.dispatch"
ADMISSION_CHECK = "careerbench_runner.jobs.admission.AdmissionGate.check"


class Spawner(EchoInterface):
    """Starts an echo advisor for each dataset. A test double."""

    key = "spawner"
    label = "Spawned echo"
    is_default = False
    previous_targets: ClassVar[list] = []

    def create_job_target(self, name, previous=None):
        type(self).previous_targets.append(previous)
        return Target.objects.create(name=name, interface=self.key, status=TargetStatus.PROVISIONING)


class JobTargetTests(TestCase):
    def setUp(self) -> None:
        Spawner.previous_targets = []
        self.enterContext(temporary_interface(Spawner))
        self.enterContext(patch(ADMISSION_CHECK))
        self.persona = Persona.objects.create(user_persona="A learner.", slug="learner")
        self.goal = GoalDefinition.objects.create(
            content_id=uuid.uuid4(), slug="explore", name="Explore", body="Explore.", content_hash="h"
        )

    def submit(self) -> SyntheticJob:
        submission = JobSubmissionSchema(
            job_name="My dataset", persona_ids=[self.persona.uuid], goal_ids=[self.goal.content_id], multiplier=2
        )
        with patch(DISPATCH) as dispatch:
            accepted = JobSubmissionService().submit_on_new_target(submission, "spawner")
        dispatch.assert_not_called()
        return SyntheticJob.objects.get(uuid=accepted.synthetic_job_id)

    def settle(self, job: SyntheticJob, status: str) -> None:
        job.transcripts.update(status=status)
        JobStatusReconciler().reconcile(job.transcripts.first())

    def test_the_job_waits_for_its_own_target_and_starts_when_it_is_up(self) -> None:
        job = self.submit()
        target = job.target
        self.assertTrue(target.job_scoped)
        self.assertEqual(target.status, TargetStatus.PROVISIONING)
        self.assertTrue(target.name.startswith("my-dataset-"))
        self.assertEqual(job.status, JobStatus.PENDING)
        self.assertEqual(job.transcripts.filter(status=TranscriptStatus.PENDING).count(), 2)

        with patch(DISPATCH) as dispatch:
            TargetService().mark_ready(target, "https://up.test")
            TargetService().mark_ready(target, "https://up.test")
        dispatch.assert_called_once()
        self.assertEqual(len(dispatch.call_args.args[0]), 2)
        target.refresh_from_db()
        self.assertEqual((target.status, target.url), (TargetStatus.READY, "https://up.test"))

    def test_a_target_that_never_starts_fails_the_job_waiting_for_it(self) -> None:
        job = self.submit()
        TargetService().mark_failed(job.target, "no capacity")
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.FAILED)
        self.assertEqual(set(job.transcripts.values_list("completion_reason", flat=True)), {"target_failed"})
        self.assertEqual(job.target.status, TargetStatus.FAILED)

    def test_the_target_is_torn_down_when_its_job_settles(self) -> None:
        job = self.submit()
        with patch(DISPATCH):
            TargetService().mark_ready(job.target, "https://up.test")
        self.settle(job, TranscriptStatus.COMPLETED)
        job.target.refresh_from_db()
        self.assertEqual(job.target.status, TargetStatus.TORN_DOWN)

    def test_a_shared_target_stays_up_when_a_job_on_it_settles(self) -> None:
        target = Target.objects.create(name="shared", interface="spawner", url="https://up.test")
        job = SyntheticJob.objects.create(name="j", target=target)
        job.transcripts.create(persona=self.persona, goal=self.goal)
        self.settle(job, TranscriptStatus.COMPLETED)
        target.refresh_from_db()
        self.assertEqual(target.status, TargetStatus.READY)

    def test_resuming_starts_a_new_target_like_the_one_that_is_gone(self) -> None:
        job = self.submit()
        first = job.target
        with patch(DISPATCH):
            TargetService().mark_ready(first, "https://up.test")
        self.settle(job, TranscriptStatus.FAILED)

        with patch(DISPATCH) as dispatch:
            JobResumeService().resume(job.uuid)
        dispatch.assert_not_called()
        job.refresh_from_db()
        self.assertNotEqual(job.target, first)
        self.assertTrue(job.target.job_scoped)
        self.assertEqual(Spawner.previous_targets, [None, first])
        self.assertEqual(job.status, JobStatus.PENDING)

        with patch(DISPATCH) as dispatch:
            TargetService().mark_ready(job.target, "https://up-again.test")
        dispatch.assert_called_once()

    def test_only_interfaces_with_the_hook_offer_a_target_per_dataset(self) -> None:
        self.assertTrue(Spawner().offers_job_targets)
        self.assertFalse(EchoInterface().offers_job_targets)
