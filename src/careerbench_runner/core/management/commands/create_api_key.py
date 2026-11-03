"""Create a REST framework API key for service clients."""
from django.core.management.base import BaseCommand
from rest_framework_api_key.models import APIKey

from careerbench_runner.core.models import ReadOnlyAPIKey


class Command(BaseCommand):
    help = "Create an API key (Authorization: Api-Key <key>)"

    def add_arguments(self, parser) -> None:
        parser.add_argument("name", type=str, help="Label for the key")
        parser.add_argument("--read-only", action="store_true", help="Allow GET/HEAD/OPTIONS only")

    def handle(self, *args, **options) -> None:
        model = ReadOnlyAPIKey if options["read_only"] else APIKey
        api_key, key = model.objects.create_key(name=options["name"])
        kind = "read-only API key" if options["read_only"] else "API key"
        self.stdout.write(self.style.SUCCESS(f"Created {kind} '{api_key.name}'"))
        self.stdout.write(f"Key (store securely): {key}")
        self.stdout.write("To use it from this shell (curl examples in the docs read RUNNER_API_KEY):")
        self.stdout.write(f"export RUNNER_API_KEY='{key}'")
