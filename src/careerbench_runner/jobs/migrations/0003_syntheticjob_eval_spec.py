from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("jobs", "0002_syntheticjob_auto_evaluate"),
    ]

    operations = [
        migrations.AddField(
            model_name="syntheticjob",
            name="eval_spec",
            field=models.JSONField(
                blank=True,
                help_text=(
                    "Optional eval-run knobs captured at job creation: judges, "
                    "eval_ids, applicability_model, applicability_provider, "
                    "judge_mode. Auto-eval and a later evaluate-job that omits "
                    "those fields use this."
                ),
                null=True,
            ),
        ),
        migrations.AlterField(
            model_name="syntheticjob",
            name="auto_evaluate",
            field=models.BooleanField(
                default=True,
                help_text=(
                    "Run evals automatically once generation finishes (an eval run with "
                    "the job's eval_spec, or the deployment defaults when that is empty, "
                    "plus whatever the installed checks apps hook onto job completion). "
                    "False = manual: trigger evals yourself via POST /api/evaluate-job."
                ),
            ),
        ),
        migrations.AlterField(
            model_name="evalrun",
            name="judges",
            field=models.JSONField(
                default=list,
                help_text=(
                    "Panel snapshot: list of {provider, model_identifier} plus "
                    "optional Anthropic effort."
                ),
            ),
        ),
    ]
