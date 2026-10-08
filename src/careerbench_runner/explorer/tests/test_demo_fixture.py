"""The bundled Explorer demo fixture still loads against the current schema.

It is the only way to see the Explorer without an advisor and provider keys, and a
schema change that breaks it is otherwise found by a person running
`just load-fixtures`.
"""
from __future__ import annotations

import unittest
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase

from careerbench_runner.content.models import EvalDefinition, GoalDefinition, Persona
from careerbench_runner.jobs.models import EvalResult, EvalRun, SyntheticJob, Transcript

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "explorer_demo.json"


@unittest.skipUnless(FIXTURE.exists(), "the demo fixture is not bundled yet")
class DemoFixtureTests(TestCase):
    def test_loaddata_explorer_demo(self) -> None:
        call_command("loaddata", "explorer_demo", verbosity=0)
        self.assertEqual(EvalRun.objects.count(), 2)
        self.assertEqual(SyntheticJob.objects.count(), 2)
        self.assertEqual(Transcript.objects.count(), 8)
        self.assertEqual(Persona.objects.count(), 2)
        self.assertEqual(GoalDefinition.objects.count(), 2)
        self.assertEqual(EvalDefinition.objects.count(), 2)
        outcomes = set(EvalResult.objects.values_list("passed", flat=True))
        self.assertEqual(outcomes, {True, False, None})
