from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from management_auth.models import APICredential


class Command(BaseCommand):
    help = "Set the hourly management API budget for explicit credential UUIDs."

    def add_arguments(self, parser):
        parser.add_argument("credential_ids", nargs="+", type=UUID)
        parser.add_argument(
            "--disable",
            action="store_true",
            help="Restore the standard per-minute budget.",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        credential_ids = set(options["credential_ids"])
        exempt = not options["disable"]
        credentials = APICredential.objects.filter(pk__in=credential_ids)
        credentials.exclude(rate_limit_exempt=exempt).update(
            rate_limit_exempt=exempt, revision=F("revision") + 1, updated_at=timezone.now()
        )
        rows = list(credentials.values_list("pk", "name"))
        missing = credential_ids - {pk for pk, _ in rows}
        if missing:
            raise CommandError(f"Unknown credential UUIDs: {', '.join(map(str, sorted(missing)))}")

        for pk, name in rows:
            self.stdout.write(f"{pk} {name}: rate_limit_exempt={exempt}")
