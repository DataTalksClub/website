"""Send (or preview) today's operator digest of new course applications.

The ``courses.application-digest`` schedule runs this daily from 09:00
Berlin; the command is the manual trigger. It sends at most once per Berlin
day whatever the hour, and ``--dry-run`` prints the per-course counts
without recording or queueing anything.
"""

from django.core.management.base import BaseCommand
from django.utils import timezone

from courses.services.application_notifications import (
    collect_new_applications,
    digest_context,
    digest_day,
    digest_window,
    send_application_digest,
)


class Command(BaseCommand):
    help = "Send today's operator digest of new course applications (once per Berlin day)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print the digest counts without recording or sending.",
        )

    def handle(self, *args, **options):
        now = timezone.now()
        day = digest_day(now)
        if options["dry_run"]:
            start, end, included = digest_window(now)
            registrations = collect_new_applications(start, end, included)
            self.stdout.write(f"Digest date: {day.isoformat()}")
            self.stdout.write(f"New applications: {len(registrations)}")
            if registrations:
                for course in digest_context(registrations, start, end)["digest_courses"]:
                    self.stdout.write(
                        f"{course['title']}: {course['new_label']}, "
                        f"{course['pending_label']} pending: {course['review_url']}"
                    )
            return
        digest = send_application_digest(now=now)
        if digest is None:
            self.stdout.write(f"Application digest for {day} already recorded; nothing sent.")
        elif digest.status == digest.Status.SKIPPED_EMPTY:
            self.stdout.write(f"Application digest for {day}: no new applications; nothing sent.")
        else:
            self.stdout.write(
                f"Application digest for {day}: {digest.application_count} application(s) "
                f"across {digest.course_count} course(s) queued to "
                f"{digest.recipient_count} recipient(s)."
            )
