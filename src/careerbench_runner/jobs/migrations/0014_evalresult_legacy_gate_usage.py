from django.db import migrations, models
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import F, Q

# Per-stage token columns shipped with the code that records gate and judge usage apart.
STAGE_TRACKING_MIGRATION = "0007_evalresult_stage_token_fields"


def move_legacy_gate_usage(apps, schema_editor):
    """Rows written before gate usage had its own columns: everything on them was the gate's.

    The old batch path added gate usage into the columns 0007 renamed to judge_*. A pair the gate
    ruled out, or whose gate output failed validation, never reached a judge, so its usage moves
    over whole. Current code never writes judge tokens to such rows, so re-running is a no-op.
    """
    EvalResult = apps.get_model("jobs", "EvalResult")
    legacy = EvalResult.objects.filter(
        judge_prompt_tokens__gt=0, applicability_prompt_tokens=0, applicability_cost=0
    )
    ruled_out = Q(applicable=False, judge_model="")
    gate_failed = Q(reasoning="Applicability gate failed")
    legacy.filter(ruled_out | gate_failed).update(
        applicability_prompt_tokens=F("judge_prompt_tokens"),
        applicability_completion_tokens=F("judge_completion_tokens"),
        applicability_cost=F("total_cost"),
        judge_prompt_tokens=0,
        judge_completion_tokens=0,
    )


def flag_runs_before_cost_tracking(apps, schema_editor):
    """Runs started before per-stage cost tracking went live were recorded at least partly by the old code."""
    applied = (
        MigrationRecorder.Migration.objects.using(schema_editor.connection.alias)
        .filter(app="jobs", name=STAGE_TRACKING_MIGRATION)
        .values_list("applied", flat=True)
        .first()
    )
    if applied is None:
        return
    EvalRun = apps.get_model("jobs", "EvalRun")
    EvalRun.objects.filter(created_at__lt=applied).update(costs_incomplete=True)


class Migration(migrations.Migration):

    dependencies = [
        ("jobs", "0013_evalresult_cache_write_tokens"),
    ]

    operations = [
        migrations.AddField(
            model_name="evalrun",
            name="costs_incomplete",
            field=models.BooleanField(
                default=False,
                help_text=(
                    "Started before gate and judge usage were recorded separately: panel gates and synchronous "
                    "calls weren't recorded, so the run's grading cost undercounts."
                ),
            ),
        ),
        migrations.RunPython(move_legacy_gate_usage, migrations.RunPython.noop),
        migrations.RunPython(flag_runs_before_cost_tracking, migrations.RunPython.noop),
    ]
