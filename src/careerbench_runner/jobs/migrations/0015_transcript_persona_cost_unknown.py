from django.db import migrations, models
from django.db.models import Exists, OuterRef


def unrecorded_learner_cost_to_unknown(apps, schema_editor):
    """Finished conversations whose learner spoke but whose learner usage was never saved.

    Runs from before per-turn learner tracking, and conversations that failed partway (the
    failure save skipped the learner fields). Any recorded learner call has input tokens.
    """
    Transcript = apps.get_model("jobs", "Transcript")
    Message = apps.get_model("jobs", "Message")
    learner_spoke = Exists(Message.objects.filter(transcript=OuterRef("pk"), type="learner"))
    unrecorded = Transcript.objects.filter(
        learner_spoke,
        status__in=["completed", "failed"],
        persona_prompt_tokens=0,
    )
    unrecorded.update(persona_total_cost=None)


def unknown_learner_cost_to_zero(apps, schema_editor):
    Transcript = apps.get_model("jobs", "Transcript")
    Transcript.objects.filter(persona_total_cost__isnull=True).update(persona_total_cost=0.0)


class Migration(migrations.Migration):
    dependencies = [
        ("jobs", "0014_evalresult_legacy_gate_usage"),
    ]

    operations = [
        migrations.AlterField(
            model_name="transcript",
            name="persona_total_cost",
            field=models.FloatField(
                blank=True,
                default=0.0,
                null=True,
                help_text="Learner spend in USD; null when the learner ran but its usage was never recorded.",
            ),
        ),
        migrations.RunPython(unrecorded_learner_cost_to_unknown, unknown_learner_cost_to_zero),
    ]
