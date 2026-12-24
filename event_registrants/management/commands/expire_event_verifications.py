"""Report or expire event seats whose email confirmation window has passed.

    manage.py expire_event_verifications                    counts, changes nothing
    manage.py expire_event_verifications --backlog          the pre-schedule backlog, counts only
    manage.py expire_event_verifications --backlog --apply  expire that backlog

The worker's ``event_registrants.expire_verifications`` schedule expires seats
whose window closed on or after ``verification_expiry.BACKLOG_BEFORE``.  Seats
already overdue before that are left for the owner to release with
``--backlog --apply``.  Expiry sends no mail.  Counts only: never an address.
"""

from django.core.management.base import BaseCommand
from django.utils import timezone

from event_registrants import verification_expiry


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument(
            "--backlog",
            action="store_true",
            help="The seats already overdue before the schedule was enabled.",
        )
        parser.add_argument("--apply", action="store_true", help="Expire them (default: count).")

    def handle(self, *args, **options):
        now = timezone.now()
        backlog = options["backlog"]
        seats = verification_expiry.overdue_seats(now=now, backlog=backlog)
        label = "backlog" if backlog else "current"
        self.stdout.write(f"overdue pending seats ({label}): {seats.count()}")
        self.stdout.write(
            f"  on events still to come: {seats.filter(event__start_datetime__gt=now).count()}"
        )
        self.stdout.write(
            f"  on events with a seat limit: {seats.filter(event__max_participants__gt=0).count()}"
        )
        if not options["apply"]:
            self.stdout.write("dry run: nothing changed (pass --apply)")
            return
        expired = verification_expiry.expire_overdue(now=now, backlog=backlog, limit=None)
        self.stdout.write(f"expired: {expired}")
