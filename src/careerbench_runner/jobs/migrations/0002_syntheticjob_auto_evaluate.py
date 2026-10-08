from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("jobs", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="syntheticjob",
            name="auto_evaluate",
            field=models.BooleanField(
                default=True,
                help_text=(
                    "Run evals automatically once generation finishes (an eval "
                    "run with the deployment's default judge panel, plus "
                    "whatever the installed checks apps hook onto job "
                    "completion). False = manual: trigger evals yourself via "
                    "POST /api/evaluate-job."
                ),
            ),
        ),
    ]
