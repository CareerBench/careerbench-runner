from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("jobs", "0009_evalresult_cached_tokens"),
    ]

    operations = [
        migrations.AddField(
            model_name="evalresult",
            name="applicability_cost",
            field=models.FloatField(default=0.0),
        ),
    ]
