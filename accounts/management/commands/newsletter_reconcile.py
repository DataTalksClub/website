"""Run the newsletter reconciliation now; prints counts only, never addresses."""

import json

from django.core.management.base import BaseCommand, CommandError

from accounts.services.newsletter_reconcile import reconcile


class Command(BaseCommand):
    help = "Compare newsletter consent with Relay and report counts only. Never subscribe contacts."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument(
            "--apply",
            action="store_true",
            help="Disabled. Historical consent cannot restore a subscription.",
        )
        mode.add_argument("--report-only", action="store_true", help="Count only; push nothing.")
        parser.add_argument(
            "--time-budget",
            type=int,
            default=3000,
            help="Seconds before remaining gaps are deferred.",
        )

    def handle(self, *args, **options):
        if options["apply"]:
            raise CommandError(
                "Reconciliation is report-only. Missing contacts may have been erased."
            )
        run = reconcile(time_budget=options["time_budget"])
        self.stdout.write(
            json.dumps(
                {
                    "run_id": run.pk,
                    "applied": run.applied,
                    "status": run.status,
                    "counts": run.counts,
                },
                sort_keys=True,
            )
        )
