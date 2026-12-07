"""Run the newsletter reconciliation now; prints counts only, never addresses."""

import json

from django.core.management.base import BaseCommand

from accounts.services.newsletter_reconcile import reconcile


class Command(BaseCommand):
    help = (
        "Compare every confirmed, ticked newsletter consent with Relay dtc/dtc-newsletter. "
        "--report-only counts gaps without pushing; --apply pushes them (Relay opt-outs are never "
        "overridden). Without either flag NEWSLETTER_RECONCILE_APPLY decides. Prints counts only."
    )

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--apply", action="store_true", help="Push the gaps.")
        mode.add_argument("--report-only", action="store_true", help="Count only; push nothing.")
        parser.add_argument(
            "--time-budget",
            type=int,
            default=3000,
            help="Seconds before remaining gaps are deferred.",
        )

    def handle(self, *args, **options):
        apply = True if options["apply"] else False if options["report_only"] else None
        run = reconcile(apply=apply, time_budget=options["time_budget"])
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
