"""Export the same Slack join decisions shown in Studio."""

import json

from community_base.kernel.services import ServiceContext
from django.core.exceptions import PermissionDenied
from django.core.management.base import BaseCommand, CommandError

from core.idempotency import IdempotencyConflict, IdempotencyInProgress
from slack_access.join_management import OUTCOMES, member_join_report, record_outcome
from slack_access.models import MemberJoinEvent


class Command(BaseCommand):
    help = "Report Dapier join decisions and the Moderator queue status as JSON."

    def add_arguments(self, parser):
        parser.add_argument("--actor-id", type=int, required=True, help="Staff user ID for audit.")
        parser.add_argument("--since", help="Inclusive ISO timestamp with an offset.")
        parser.add_argument("--join-id", type=int)
        parser.add_argument("--classification", choices=MemberJoinEvent.Classification.values)
        parser.add_argument("--after", type=int)
        parser.add_argument("--limit", type=int)
        parser.add_argument("--record-outcome", choices=OUTCOMES)
        parser.add_argument("--idempotency-key")

    def handle(self, *args, **options):
        context = ServiceContext.from_current(
            actor_ref=f"user:{options['actor_id']}", idempotency_key=options["idempotency_key"]
        )
        filters = {
            key: options[key]
            for key in ("since", "join_id", "classification", "after", "limit")
            if options[key] is not None
        }
        outcome = options["record_outcome"]
        try:
            if outcome:
                if set(filters) != {"join_id"}:
                    raise CommandError(
                        "Recording an outcome requires --join-id as the only filter."
                    )
                result = record_outcome(
                    {"join_id": filters["join_id"], "outcome": outcome}, context=context
                )
            else:
                result = member_join_report(filters, context=context)
        except (PermissionDenied, IdempotencyConflict, IdempotencyInProgress, ValueError) as error:
            raise CommandError(str(error)) from None
        self.stdout.write(json.dumps(result, indent=2))
