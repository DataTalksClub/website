"""Mail a free session's recording to the people who asked for it.

The recipients are the confirmed requests from the QR form on the session
materials page (``AcademySignup`` rows of kind ``recording`` for the session)
and the confirmed seats of the session's event (native registrations and the
ones moved from the retired signup backend).  An address is mailed once per
session however many ways it asked; unconfirmed requests and unverified seats
get nothing.  It replaces the retired backend's ``{"task": "recording"}``.

Dry run by default: it prints how many addresses would be mailed and writes
nothing.  ``--apply`` queues the mail (``academy-recording``, from Alexey, with
replies to him); a second ``--apply`` for the same session queues nothing new,
because every send carries a per-session, per-address idempotency key.
``--only-test`` limits it to the test addresses (``dev+...@dtcdev.click``,
``+academytest``) for a controlled live check.  Output is counts only.

    python manage.py send_academy_recording --session session-3 \\
        --recording-url https://... [--materials-url https://...] [--apply]
"""

from __future__ import annotations

import json
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.core.validators import URLValidator
from django.db import transaction

from academy import presentation, signups
from academy.models import AcademySignup
from content import catalogue


def recipients(session: dict[str, Any], series_slug: str, *, only_test: bool) -> dict[str, str]:
    """Confirmed addresses for one session, ``{normalized email: name}``."""

    from community_base.events.models import EventRegistration

    found: dict[str, str] = {}
    rows = AcademySignup.objects.filter(
        kind=AcademySignup.Kind.RECORDING,
        session=session["id"],
        confirmed_at__isnull=False,
    )
    rows = rows.filter(is_test=True) if only_test else rows.filter(is_test=False)
    for email, name in rows.values_list("normalized_email", "name"):
        found.setdefault(email, name)
    if only_test:
        return found
    seats = EventRegistration.objects.filter(
        event__event_series__slug=series_slug,
        event__series_position=session["number"],
        status__in=(EventRegistration.Status.CONFIRMED, EventRegistration.Status.ATTENDED),
    )
    for email, name in seats.values_list("normalized_email", "display_name"):
        if email and not signups.is_test_address(email):
            found.setdefault(email.lower(), (name or "").split(" ")[0])
    return found


class Command(BaseCommand):
    help = "Mail a free Academy session's recording to its confirmed requests and seats."

    def add_arguments(self, parser):
        parser.add_argument("--session", required=True, help="the session id, e.g. session-3")
        parser.add_argument("--recording-url", required=True)
        parser.add_argument("--materials-url", default="")
        parser.add_argument("--only-test", action="store_true")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        from course_management.package_mail import mail_idempotency_key, send_package_mail

        page = presentation.sessions_page_of(catalogue.academy_pages())
        if page is None:
            raise CommandError("academy_sessions_page_missing")
        data = page["data"]
        session = next((s for s in data["sessions"] if s["id"] == options["session"]), None)
        if session is None:
            raise CommandError("unknown_session")
        validate = URLValidator(schemes=["https"])
        for key in ("recording_url", "materials_url"):
            if options[key]:
                try:
                    validate(options[key])
                except Exception as error:
                    raise CommandError(f"invalid_{key}") from error
        found = recipients(session, data["series"]["calendar_slug"], only_test=options["only_test"])
        queued = 0
        if options["apply"]:
            context = {
                "session_title": session["title"],
                "recording_url": options["recording_url"],
                "materials_url": options["materials_url"],
                "sessions_url": signups.academy_url("sessions/"),
            }
            for email, name in sorted(found.items()):
                with transaction.atomic():
                    send_package_mail(
                        purpose=signups.RECORDING_PURPOSE,
                        to=email,
                        context={**context, "user_name": name},
                        idempotency_key=mail_idempotency_key(
                            signups.RECORDING_PURPOSE, session["id"], signups.digest(email)[:24]
                        ),
                        category="events",
                        sender=signups.SESSIONS_SENDER,
                        extra={"reply_to": [signups.SESSIONS_REPLY_TO]},
                    )
                queued += 1
        self.stdout.write(
            json.dumps(
                {
                    "applied": bool(options["apply"]),
                    "session": session["id"],
                    "recipients": len(found),
                    "queued": queued,
                    "only_test": bool(options["only_test"]),
                },
                indent=2,
                sort_keys=True,
            )
        )
