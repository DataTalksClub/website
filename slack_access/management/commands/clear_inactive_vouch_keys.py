"""Retire vouch links that no longer lead anywhere.

A vouch link is valid only for an unsponsored request that is still
waiting: pending with no join recorded, or a banned join-flow request
under an open appeal. Every transition that closes the request to
vouching now clears ``Application.vouch_key`` as it writes; this command
clears the keys that went stale before that (run once after deploying
migration 0015), and stays useful as a steady-state sweep.

Without ``--dry-run`` the command clears the stale keys in batches and
prints how many it cleared; with ``--dry-run`` it only prints how many it
would clear.
"""

from django.core.management.base import BaseCommand
from django.db.models import QuerySet

from slack_access.models import Application, JoinFlowAppeal, Suspension


def stale_vouch_keys() -> QuerySet:
    """Requests whose link is already invalid but whose key is still set."""
    open_appeal_applications = JoinFlowAppeal.objects.filter(
        state=JoinFlowAppeal.State.OPEN, application__isnull=False
    ).values("application_id")
    valid_pending = Application.objects.filter(
        sponsor__isnull=True,
        state=Application.State.PENDING,
        joined_at__isnull=True,
    ).values("pk")
    valid_appeals = Application.objects.filter(
        sponsor__isnull=True,
        state=Application.State.BANNED,
        suspension=Suspension.JOIN_FLOW,
        pk__in=open_appeal_applications,
    ).values("pk")
    return (
        Application.objects.filter(vouch_key__isnull=False)
        .exclude(pk__in=valid_pending)
        .exclude(pk__in=valid_appeals)
    )


class Command(BaseCommand):
    help = "Clear vouch keys whose link is already invalid (sponsored or closed requests)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Only report how many stale keys exist; change nothing.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=1000,
            help="How many keys to clear per UPDATE statement (default: 1000).",
        )

    def handle(self, *args, **options):
        batch_size = options["batch_size"]
        if batch_size < 1:
            self.stderr.write("--batch-size must be at least 1.")
            return
        if options["dry_run"]:
            self.stdout.write(f"Would clear {stale_vouch_keys().count()} stale vouch keys.")
            return
        cleared = 0
        while True:
            batch = list(stale_vouch_keys().values_list("pk", flat=True)[:batch_size])
            if not batch:
                break
            Application.objects.filter(pk__in=batch).update(vouch_key=None)
            cleared += len(batch)
        self.stdout.write(f"Cleared {cleared} stale vouch keys.")
