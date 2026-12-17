"""Pin compatible Relay CLI publications for new DTC deliveries now.

The worker's ``core.mail-template-versions`` schedule runs the same refresh
every five minutes; this command is for an operator who wants a CLI publish
to apply at once, or to see what each purpose pins. It only reads Relay.
"""

from django.core.management.base import BaseCommand
from django.db.models import F

from core.mail_template_versions import refresh_published_versions
from core.models import MailTemplatePublication


def relay_client():
    from community_base.mail.relay import configured_client

    return configured_client()


class Command(BaseCommand):
    help = "Pin each mail purpose to its newest compatible published Relay version"
    requires_system_checks = []

    def handle(self, *args, **options):
        changes = refresh_published_versions(relay_client())
        for change in changes:
            self.stdout.write(
                f"pinned: {change.key} v{change.previous} -> v{change.version} "
                f"(repository v{change.source_version})"
            )
        if not changes:
            self.stdout.write("no pin changed")
        edited = MailTemplatePublication.objects.filter(source_version__isnull=False).exclude(
            version=F("source_version")
        )
        for row in edited:
            self.stdout.write(
                f"in use: {row.key} v{row.version} (repository v{row.source_version})"
            )
