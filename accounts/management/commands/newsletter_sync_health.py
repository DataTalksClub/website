"""Check the newsletter sync now and alert the ops channel; counts only."""

import json

from django.core.management.base import BaseCommand

from accounts.services.newsletter_sync_health import check_and_alert, ops_recipient, send_test_alert


class Command(BaseCommand):
    help = (
        "Check the newsletter sync (stuck push jobs, unsynced opted-in addresses, reconciliation "
        "freshness) and alert the ops mailbox. --test-alert sends one marked test alert to the ops "
        "mailbox only."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--test-alert", action="store_true", help="Send a marked test alert to ops."
        )

    def handle(self, *args, **options):
        if options["test_alert"]:
            delivery = send_test_alert()
            domain = ops_recipient().rsplit("@", 1)[1]
            self.stdout.write(
                json.dumps(
                    {
                        "test_alert": "queued",
                        "delivery_id": str(getattr(delivery, "pk", "")),
                        "ops_domain": domain,
                    }
                )
            )
            return
        self.stdout.write(json.dumps({"problems": check_and_alert()}, sort_keys=True))
