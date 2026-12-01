from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("jobs", "0008_transcript_persona_token_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="evalresult",
            name="applicability_cached_tokens",
            field=models.IntegerField(default=0),
        ),
        migrations.AddField(
            model_name="evalresult",
            name="judge_cached_tokens",
            field=models.IntegerField(default=0),
        ),
    ]
