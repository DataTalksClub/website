"""Run one livestream reconcile tick on demand, now.

``manage.py reconcile_livestream`` advances every due livestream row as far
as the clock and the providers allow -- the same idempotent work the
per-minute worker tick does, safe to run after a stall: a prepared link that
never got its notice gets exactly one notice batch, a row without a prepared
link gets nothing, and a link that already has its batch never queues again.
Prints only how many rows advanced.
"""

from django.core.management.base import BaseCommand

from event_livestream.services import reconcile_due


class Command(BaseCommand):
    help = "Advance every due livestream row once (safe recovery after a stall)."

    def handle(self, *args, **options) -> None:
        advanced = reconcile_due()
        self.stdout.write(f"reconciled: {advanced}")
