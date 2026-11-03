from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0002_read_only_api_key"),
    ]

    operations = [
        migrations.CreateModel(
            name="ProviderKey",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "provider",
                    models.CharField(
                        choices=[("anthropic", "Anthropic"), ("openrouter", "OpenRouter"), ("openai", "OpenAI")],
                        max_length=32,
                        unique=True,
                    ),
                ),
                ("value", models.TextField()),
            ],
        ),
    ]
