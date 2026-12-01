"""Migration 0014: gate usage recorded in the judge columns moves to the gate's, and older runs are flagged."""
from __future__ import annotations

import importlib
from datetime import timedelta
from types import SimpleNamespace

from django.apps import apps as django_apps
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase
from django.utils import timezone

from careerbench_runner.evals.tests.test_gates import GateRunFixture
from careerbench_runner.explorer.pricing_display import run_grading_cost
from careerbench_runner.jobs.enums import EvalResultStatus, JudgeMode
from careerbench_runner.jobs.models import EvalResult, EvalRun

migration = importlib.import_module("careerbench_runner.jobs.migrations.0014_evalresult_legacy_gate_usage")

LEGACY_PROMPT = 2000
LEGACY_COMPLETION = 300
LEGACY_COST = 0.0115

# RunPython hands each step a schema editor; the steps only read its connection.
SCHEMA_EDITOR = SimpleNamespace(connection=connection)


def move_legacy_gate_usage() -> None:
    migration.move_legacy_gate_usage(django_apps, SCHEMA_EDITOR)


def flag_runs_before_cost_tracking() -> None:
    migration.flag_runs_before_cost_tracking(django_apps, SCHEMA_EDITOR)


class LegacyGateUsageTests(GateRunFixture, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.run = EvalRun.objects.create(
            name="old", synthetic_job=self.job, judge_mode=JudgeMode.BATCH,
            applicability_model="anthropic/claude-opus-5-5",
        )

    def legacy_row(self, **fields) -> EvalResult:
        """A row the way the old batch path wrote it: every stage's usage in the (now judge_*) columns."""
        values = {
            "eval_run": self.run,
            "transcript": self.tx,
            "eval_definition": self.single_eval,
            "eval_tree": "h",
            "status": EvalResultStatus.COMPLETED,
            "judge_prompt_tokens": LEGACY_PROMPT,
            "judge_completion_tokens": LEGACY_COMPLETION,
            "total_cost": LEGACY_COST,
        }
        values.update(fields)
        return EvalResult.objects.create(**values)

    def assert_moved_to_gate(self, row: EvalResult) -> None:
        row.refresh_from_db()
        self.assertEqual(row.applicability_prompt_tokens, LEGACY_PROMPT)
        self.assertEqual(row.applicability_completion_tokens, LEGACY_COMPLETION)
        self.assertAlmostEqual(row.applicability_cost, LEGACY_COST)
        self.assertEqual((row.judge_prompt_tokens, row.judge_completion_tokens), (0, 0))
        self.assertAlmostEqual(row.total_cost, LEGACY_COST)

    def assert_untouched(self, row: EvalResult, before: dict) -> None:
        row.refresh_from_db()
        after = {
            "applicability_prompt_tokens": row.applicability_prompt_tokens,
            "applicability_cost": row.applicability_cost,
            "judge_prompt_tokens": row.judge_prompt_tokens,
            "judge_completion_tokens": row.judge_completion_tokens,
        }
        self.assertEqual(after, before)

    def test_a_pair_the_gate_ruled_out_moves_to_the_gate_and_is_counted(self) -> None:
        row = self.legacy_row(applicable=False, judge_provider="", judge_model="")
        self.assertEqual(run_grading_cost(self.run).gate_usd, 0.0)

        move_legacy_gate_usage()

        self.assert_moved_to_gate(row)
        cost = run_grading_cost(self.run)
        self.assertAlmostEqual(cost.gate_usd, LEGACY_COST)
        self.assertEqual(cost.judges_usd, 0.0)

    def test_a_gate_whose_output_failed_validation_moves_to_the_gate(self) -> None:
        row = self.legacy_row(
            applicable=True, error=True, reasoning="Applicability gate failed",
            judge_provider="anthropic", judge_model="claude-opus-5-5",
        )
        move_legacy_gate_usage()
        self.assert_moved_to_gate(row)

    def test_a_judged_pair_keeps_its_summed_usage_under_the_judge(self) -> None:
        row = self.legacy_row(
            applicable=True, passed=True, reasoning="Looks good",
            judge_provider="anthropic", judge_model="claude-opus-5-5",
        )
        move_legacy_gate_usage()
        self.assert_untouched(row, {
            "applicability_prompt_tokens": 0,
            "applicability_cost": 0.0,
            "judge_prompt_tokens": LEGACY_PROMPT,
            "judge_completion_tokens": LEGACY_COMPLETION,
        })

    def test_a_row_written_by_the_current_code_is_left_alone(self) -> None:
        row = self.legacy_row(
            applicable=False, judge_provider="", judge_model="",
            applicability_prompt_tokens=1500, applicability_cost=0.02,
        )
        move_legacy_gate_usage()
        self.assert_untouched(row, {
            "applicability_prompt_tokens": 1500,
            "applicability_cost": 0.02,
            "judge_prompt_tokens": LEGACY_PROMPT,
            "judge_completion_tokens": LEGACY_COMPLETION,
        })

    def test_running_it_again_changes_nothing(self) -> None:
        row = self.legacy_row(applicable=False, judge_provider="", judge_model="")
        move_legacy_gate_usage()
        move_legacy_gate_usage()
        self.assert_moved_to_gate(row)


class FlagRunsBeforeCostTrackingTests(GateRunFixture, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.tracking_since = timezone.now() - timedelta(days=1)
        MigrationRecorder.Migration.objects.filter(
            app="jobs", name=migration.STAGE_TRACKING_MIGRATION
        ).update(applied=self.tracking_since)

    def run_created_at(self, created_at) -> EvalRun:
        run = EvalRun.objects.create(name="r", synthetic_job=self.job)
        EvalRun.objects.filter(pk=run.pk).update(created_at=created_at)
        return run

    def test_runs_started_before_tracking_went_live_are_flagged(self) -> None:
        older = self.run_created_at(self.tracking_since - timedelta(hours=1))
        newer = self.run_created_at(self.tracking_since + timedelta(hours=1))

        flag_runs_before_cost_tracking()

        older.refresh_from_db()
        newer.refresh_from_db()
        self.assertTrue(older.costs_incomplete)
        self.assertFalse(newer.costs_incomplete)

    def test_nothing_is_flagged_when_the_tracking_migration_was_never_recorded(self) -> None:
        older = self.run_created_at(self.tracking_since - timedelta(hours=1))
        MigrationRecorder.Migration.objects.filter(app="jobs", name=migration.STAGE_TRACKING_MIGRATION).delete()

        flag_runs_before_cost_tracking()

        older.refresh_from_db()
        self.assertFalse(older.costs_incomplete)
