from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("jobs", "0015_transcript_persona_cost_unknown"),
    ]

    operations = [
        migrations.AddField(
            model_name="transcript",
            name="cache_write_tokens",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text='Prompt-cache writes inside the prompt-token columns: {"persona": {"5m": n, "1h": n}, "advisor": {"5m": n, "1h": n}}.',
            ),
        ),
    ]
