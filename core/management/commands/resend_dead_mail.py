"""Plan, test or run the re-send of mail that died from 9 December 2026 on.

    manage.py resend_dead_mail                       the plan; changes nothing
    manage.py resend_dead_mail --only-email a@b --send   one sample per purpose to a@b
    manage.py resend_dead_mail --send                queue the re-sends (paced, limited)

Rules and wording: ``core.mail_resend``.  Output is JSON with counts and
delivery keys; it never prints an address.
"""

from __future__ import annotations

import json
import uuid

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email

from core.mail_resend import (
    BUILDERS,
    DEFAULT_LIMIT,
    DEFAULT_PER_MINUTE,
    NEXT_STEP,
    build_plan,
    note_for,
    send_plan,
    send_tests,
)


class Command(BaseCommand):
    help = (
        "Send again the mail that died from 9 December 2026 on, with a note at the "
        "top. A dry run unless --send is given; idempotent by original delivery id."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument("--send", action="store_true", help="Queue mail; default is a plan.")
        parser.add_argument(
            "--only-email",
            default="",
            help="With --send: one sample per purpose to this address and to nobody else.",
        )
        parser.add_argument(
            "--purpose",
            action="append",
            choices=sorted(BUILDERS),
            help="Only this purpose; repeat for several. Default: all re-sendable.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=DEFAULT_LIMIT,
            help=f"Most mails one run queues (default {DEFAULT_LIMIT}; 0 for no limit).",
        )
        parser.add_argument(
            "--per-minute",
            type=int,
            default=DEFAULT_PER_MINUTE,
            help=f"Pace of the run (default {DEFAULT_PER_MINUTE}; the Relay edge allows "
            "one address 300 requests in 5 minutes and a mail is two).",
        )
        parser.add_argument(
            "--include-next-seat",
            action="store_true",
            help="When a course signup's confirmed event is over, confirm the person's "
            "next upcoming seat from that signup instead of skipping them.",
        )
        parser.add_argument(
            "--retry-context-rejections",
            action="store_true",
            help="Only retry resends Relay rejected for the known missing course fields.",
        )
        parser.add_argument("--notes", action="store_true", help="Print the note per purpose.")

    def handle(self, *args, **options) -> None:
        del args
        if options["notes"]:
            self.stdout.write(
                json.dumps({purpose: note_for(purpose) for purpose in sorted(NEXT_STEP)}, indent=2)
            )
            return
        if options["limit"] < 0 or not 1 <= options["per_minute"] <= 60:
            raise CommandError("--limit must be 0 or more and --per-minute between 1 and 60")
        only = options["only_email"].strip()
        if only:
            try:
                validate_email(only)
            except ValidationError:
                raise CommandError("--only-email is not an email address") from None
        plan = build_plan(
            purposes=options["purpose"],
            include_next_seat=options["include_next_seat"],
            retry_context_rejections=options["retry_context_rejections"],
        )
        result: dict[str, object] = {"mode": "plan", **plan.summary()}
        if options["send"] and only:
            sent = send_tests(
                plan, to=only, nonce=uuid.uuid4().hex[:10], per_minute=options["per_minute"]
            )
            result = {"mode": "test", "test_sends": sent, **plan.summary()}
        elif options["send"]:
            outcome = send_plan(plan, limit=options["limit"], per_minute=options["per_minute"])
            result = {"mode": "send", "outcome": dict(sorted(outcome.items())), **plan.summary()}
        self.stdout.write(json.dumps(result, indent=2))
