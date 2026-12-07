"""Check the newsletter sync now and alert the ops channel; counts only."""

import json

from django.core.management.base import BaseCommand

from accounts.services.newsletter_sync_health import (
    check_and_alert,
    check_and_alert_transactional,
    ops_recipient,
    send_test_alert,
    send_transactional_test_alert,
)


class Command(BaseCommand):
    help = (
        "Check the newsletter sync (stuck push jobs, unsynced opted-in addresses, reconciliation "
        "freshness) and transactional mail/submit health, and alert the ops mailbox. --test-alert "
        "sends one marked test alert to the ops mailbox only. --transactional-test-alert sends one "
        "labelled transactional drill alert to ops only."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--test-alert", action="store_true", help="Send a marked test alert to ops."
        )
        parser.add_argument(
            "--transactional-test-alert",
            action="store_true",
            help="Send a labelled transactional drill alert to ops only.",
        )
        parser.add_argument(
            "--transactional-only",
            action="store_true",
            help="Only run the transactional dead-mail/submit health check.",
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
        if options["transactional_test_alert"]:
            delivery = send_transactional_test_alert()
            domain = ops_recipient().rsplit("@", 1)[1]
            self.stdout.write(
                json.dumps(
                    {
                        "transactional_test_alert": "queued",
                        "delivery_id": str(getattr(delivery, "pk", "")),
                        "ops_domain": domain,
                        "label": "DRILL ops-only transactional_mail_test",
                    }
                )
            )
            return
        if options["transactional_only"]:
            self.stdout.write(
                json.dumps({"problems": check_and_alert_transactional()}, sort_keys=True)
            )
            return
        self.stdout.write(json.dumps({"problems": check_and_alert()}, sort_keys=True))
        self.stdout.write(
            json.dumps({"transactional_problems": check_and_alert_transactional()}, sort_keys=True)
        )
