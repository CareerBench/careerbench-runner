from django.db import migrations


def zero_coach_cost_to_unknown(apps, schema_editor):
    """Finished conversations recorded at $0 against a real AI coach never had their cost reported."""
    Transcript = apps.get_model("jobs", "Transcript")
    unreported = Transcript.objects.filter(status="completed", total_cost__lte=0)
    unreported = unreported.exclude(parent_job__target__interface="echo")
    unreported.update(total_cost=None)


def unknown_coach_cost_to_zero(apps, schema_editor):
    Transcript = apps.get_model("jobs", "Transcript")
    Transcript.objects.filter(total_cost__isnull=True).update(total_cost=0.0)


class Migration(migrations.Migration):
    dependencies = [
        ("jobs", "0011_transcript_total_cost_nullable"),
    ]

    operations = [
        migrations.RunPython(zero_coach_cost_to_unknown, unknown_coach_cost_to_zero),
    ]
