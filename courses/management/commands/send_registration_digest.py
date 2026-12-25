"""Send (or preview) today's operator digest of new course registrations.

The ``courses.registration-digest`` schedule runs this daily from 09:00
Berlin; the command is the manual trigger. It sends at most once per Berlin
day whatever the hour, and ``--dry-run`` prints the per-course counts
without recording or queueing anything.
"""

from django.core.management.base import BaseCommand
from django.utils import timezone

from courses.services.registration_digest import (
    digest_day,
    preview_registration_digest,
    send_registration_digest,
)


class Command(BaseCommand):
    help = "Send today's operator digest of new course registrations (once per Berlin day)."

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
            context = preview_registration_digest(now)
            self.stdout.write(f"Digest date: {day.isoformat()}")
            if context is None:
                self.stdout.write("New registrations: 0")
                return
            self.stdout.write(
                f"New registrations: {context['total_count']} "
                f"({context['confirmed_count']} confirmed, "
                f"{context['unconfirmed_count']} unconfirmed) "
                f"from {context['period_label']}"
            )
            for course in context["digest_courses"]:
                line = (
                    f"{course['title']}: {course['total_count']} new "
                    f"({course['confirmed_count']} confirmed, "
                    f"{course['unconfirmed_count']} unconfirmed)"
                )
                if course["review_url"]:
                    line += f"; {course['pending_review_label']} to review: {course['review_url']}"
                self.stdout.write(line)
            for queue in context["overdue_applications"]:
                self.stdout.write(
                    f"{queue['title']}: {queue['count_label']} pending for more than "
                    f"{context['overdue_days']} days. Oldest: {queue['oldest_age_label']}. "
                    f"Review: {queue['review_url']}"
                )
            return
        digest = send_registration_digest(now=now)
        if digest is None:
            self.stdout.write(f"Registration digest for {day} already recorded; nothing sent.")
        elif digest.status == digest.Status.SKIPPED_EMPTY:
            self.stdout.write(f"Registration digest for {day}: no new registrations; nothing sent.")
        else:
            self.stdout.write(
                f"Registration digest for {day}: {digest.total_count} new "
                f"({digest.confirmed_count} confirmed, {digest.unconfirmed_count} unconfirmed) "
                f"across {digest.course_count} course(s) queued to "
                f"{digest.recipient_count} recipient(s)."
            )
