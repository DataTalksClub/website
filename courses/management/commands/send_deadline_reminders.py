"""Send deadline reminders through Relay as one batch per due item.

    uv run python manage.py send_deadline_reminders [--course-slug <cohort>] [--now <ISO-8601>] [--dry-run]

The scheduled worker (``courses.services.deadline_reminders``) sends these
reminders on the package's checkpoint schedule; this command is the operator
path. Both build the same context for the ``deadline-reminder`` template, both
skip a learner who already did the work or turned reminders off, and neither
knows about the other's batches: a reminder this command sends for a deadline
is not the same Relay batch as the worker's, so run it for a deadline the
worker already reminded only on purpose.
"""

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from course_management.relay_campaigns import RelayCampaignError
from courses.deadline_reminder_events import (
    build_reminder_events,
    reminder_event_member_count,
)
from courses.deadline_reminder_payloads import (
    CLOSED,
    DRY_RUN,
    EMPTY,
    SUBMITTED,
    submit_reminder_event,
)


def aware_now(value: str):
    if not value:
        return timezone.now()

    parsed = parse_datetime(value)
    if parsed is None:
        raise CommandError("--now must be an ISO-8601 datetime.")
    if timezone.is_naive(parsed):
        current_timezone = timezone.get_current_timezone()
        parsed = timezone.make_aware(parsed, current_timezone)
    return parsed


class Command(BaseCommand):
    help = "Send deadline reminders through Relay, one batch per due item."

    def add_arguments(self, parser):
        parser.add_argument(
            "--course-slug",
            default="",
            help="Limit reminders to one course cohort slug.",
        )
        parser.add_argument(
            "--now",
            default="",
            help="Override current time with an ISO-8601 datetime.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print planned reminder batches without sending mail.",
        )

    def handle(self, *args, **options):
        # The submission rechecks each item and member against this same
        # moment, so a run planned for ``--now`` is also judged at ``--now``.
        now = aware_now(options["now"])
        events = build_reminder_events(
            now,
            course_slug=options["course_slug"],
        )
        total_members = reminder_event_member_count(events)
        self.stdout.write(f"Prepared {len(events)} reminder event(s), {total_members} member(s).")

        if options["dry_run"]:
            self.write_dry_run_events(events)
            return

        self.send_events(events, now)

    def write_dry_run_events(self, events):
        for event in events:
            self.stdout.write(f"{event.list_key}: {len(event.members)} member(s)")

    def send_events(self, events, now):
        """Submit every batch; one Relay failure must not cancel the others."""
        total_failures = 0
        for event in events:
            try:
                result = submit_reminder_event(event, now=now)
            except RelayCampaignError as error:
                total_failures += len(event.members)
                self.stderr.write(
                    f"Failed {event.list_key} ({len(event.members)} member(s)): {error}"
                )
                continue
            note = {
                SUBMITTED: "Sent",
                DRY_RUN: "Suppressed (transactional dry run)",
                CLOSED: "Skipped (no longer open)",
                EMPTY: "Skipped (nobody still misses it)",
            }[result.status]
            self.stdout.write(f"{note} {event.list_key}: {result.members} member(s)")

        if not total_failures:
            return

        # Raise only after every event has been attempted, so the task
        # still exits non-zero and surfaces in CloudWatch.
        raise CommandError(f"{total_failures} reminder member(s) failed to record.")
