from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("jobs", "0007_evalresult_stage_token_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="transcript",
            name="persona_prompt_tokens",
            field=models.IntegerField(default=0),
        ),
        migrations.AddField(
            model_name="transcript",
            name="persona_completion_tokens",
            field=models.IntegerField(default=0),
        ),
        migrations.AddField(
            model_name="transcript",
            name="persona_cached_tokens",
            field=models.IntegerField(default=0),
        ),
        migrations.AddField(
            model_name="transcript",
            name="persona_reasoning_tokens",
            field=models.IntegerField(default=0),
        ),
        migrations.AddField(
            model_name="transcript",
            name="persona_total_cost",
            field=models.FloatField(default=0.0),
        ),
    ]
