"""List dead transactional deliveries for the Relay edge-block follow-up.

Intake d44bb080: Relay's CloudFront per-IP rate limit (300 requests per
5 minutes) answers bare HTTP 403, which community-base records as a
non-retryable ``relay_http_error`` -- the delivery goes DEAD instead of
retrying.  The WAF exemption is an aws-infra change (not this repo); the
website-side follow-up lists what went dead by id only, never recipient
addresses, so the owner can approve a resend.

This command only lists: it never resends.  A resend creates a new audited
delivery (community-base mail resend API) and happens only after explicit
owner approval.
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError
from django.utils.dateparse import parse_datetime
from django.utils.timezone import get_default_timezone, is_aware, make_aware

from accounts.services.newsletter_sync_health import (
    TRANSACTIONAL_DEAD_REASONS,
    list_dead_transactional_deliveries,
)


def _parse_moment(raw: str, name: str):
    moment = parse_datetime(raw)
    if moment is None:
        raise CommandError(f"{name} must be ISO-8601, got {raw!r}")
    if not is_aware(moment):
        moment = make_aware(moment, get_default_timezone())
    return moment


class Command(BaseCommand):
    help = (
        "List dead transactional EmailDelivery rows (Relay transport/rejection "
        "codes) in a window, by id only -- never recipient addresses. "
        "Prints JSON with id, purpose, reason_code and timestamps. Never resends."
    )

    def add_arguments(self, parser):
        parser.add_argument("--since", required=True, help="Window start, ISO-8601.")
        parser.add_argument("--until", required=True, help="Window end, ISO-8601.")
        parser.add_argument(
            "--reason",
            action="append",
            default=[],
            help=(
                "Restrict to one reason code; repeatable. "
                f"Default: {', '.join(sorted(TRANSACTIONAL_DEAD_REASONS))}."
            ),
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=1000,
            help="Maximum rows to list (default 1000).",
        )

    def handle(self, *args, **options):
        since = _parse_moment(options["since"], "--since")
        until = _parse_moment(options["until"], "--until")
        reasons = options["reason"] or None
        try:
            deliveries = list_dead_transactional_deliveries(
                since=since, until=until, reasons=reasons, limit=options["limit"]
            )
        except ValueError as error:
            raise CommandError(str(error)) from None
        self.stdout.write(
            json.dumps(
                {
                    "deliveries": deliveries,
                    "count": len(deliveries),
                    "since": since.isoformat(),
                    "until": until.isoformat(),
                },
                sort_keys=True,
            )
        )
