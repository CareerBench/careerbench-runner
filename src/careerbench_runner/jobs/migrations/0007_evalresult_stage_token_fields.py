from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("jobs", "0006_evalrun_gate_slots"),
    ]

    operations = [
        migrations.RenameField(
            model_name="evalresult",
            old_name="prompt_tokens",
            new_name="judge_prompt_tokens",
        ),
        migrations.RenameField(
            model_name="evalresult",
            old_name="completion_tokens",
            new_name="judge_completion_tokens",
        ),
        migrations.AddField(
            model_name="evalresult",
            name="applicability_prompt_tokens",
            field=models.IntegerField(default=0),
        ),
        migrations.AddField(
            model_name="evalresult",
            name="applicability_completion_tokens",
            field=models.IntegerField(default=0),
        ),
        migrations.AddField(
            model_name="evalresult",
            name="applicability_reasoning_tokens",
            field=models.IntegerField(default=0),
        ),
        migrations.AddField(
            model_name="evalresult",
            name="judge_reasoning_tokens",
            field=models.IntegerField(default=0),
        ),
    ]
