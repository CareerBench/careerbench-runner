from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("jobs", "0012_transcript_zero_cost_unknown"),
    ]

    operations = [
        migrations.AddField(
            model_name="evalresult",
            name="cache_write_tokens",
            field=models.JSONField(
                blank=True,
                default=dict,
                help_text='Prompt-cache writes inside the prompt-token columns: {"judge": {"5m": n, "1h": n}, ...}.',
            ),
        ),
    ]
