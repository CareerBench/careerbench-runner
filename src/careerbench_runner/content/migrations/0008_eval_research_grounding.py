from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("content", "0007_eval_steps"),
    ]

    operations = [
        migrations.AddField(
            model_name="evaldefinition",
            name="research_grounding",
            field=models.CharField(
                blank=True,
                default="",
                help_text=(
                    "A source id from evals/_schemas/content/research_sources.yml. When set, confidence is "
                    "not_applicable and the Explorer shows that source's studies."
                ),
                max_length=255,
            ),
        ),
    ]
