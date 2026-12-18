"""Print the dead-work notice that is due now; print nothing when none is.

The production host runs this from cron and mails a non-empty answer through
its own SES account, never through Relay (``deploy/monitors/dead-work-alert.sh``).
The first line is the subject, then a blank line, then the body.
"""

from __future__ import annotations

from datetime import UTC, datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.dead_work import build_report, prune_failures, render


class Command(BaseCommand):
    help = (
        "Print the notice about durable jobs and email deliveries that died "
        "(subject, blank line, body), or nothing when no notice is due."
    )
    requires_system_checks: list[str] = []

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--digest",
            action="store_true",
            help="Report everything that died in the last 24 hours, whatever the hour.",
        )
        parser.add_argument(
            "--now",
            default="",
            help="Evaluate as of this ISO time (UTC when it carries no offset).",
        )
        parser.add_argument(
            "--drill",
            action="store_true",
            help="Print a labelled drill notice to prove the delivery path.",
        )

    def handle(self, *args, **options) -> None:
        del args
        now = timezone.now()
        if options["now"]:
            try:
                now = datetime.fromisoformat(options["now"])
            except ValueError:
                raise CommandError("--now must be an ISO date and time") from None
            if timezone.is_naive(now):
                now = now.replace(tzinfo=UTC)
        if options["drill"]:
            self.stdout.write("[datatalks.club] dead work: DRILL, nothing is wrong")
            self.stdout.write("")
            self.stdout.write(
                "This is a drill of the dead-work notice path "
                "(production host, SES, not Relay). No action is needed."
            )
            return
        prune_failures(now)
        report = build_report(now, digest=True if options["digest"] else None)
        if report is None:
            return
        subject, body = render(report)
        self.stdout.write(subject)
        self.stdout.write("")
        self.stdout.write(body, ending="")
