"""Complete registrations whose confirm-link POST failed, then tell each person once.

Background: from 2026-12-06 01:00 to 2026-12-07 ~11:50 Berlin, POST
/courses/register/finish/<token>/ raised NotSupportedError (a row-locking query on
a nullable outer join), so people who clicked "Confirm" were not registered.
The fix is live; this command finishes their registrations through the same
idempotent ``complete_pending_registration`` path and sends one apology mail
(``course-registration-recovered``) instead of the normal "you're registered".

Dry-run by default. Output is aggregate counts only: no tokens, emails or names.
Run it through ``deploy/oneoff.sh`` (never ``docker exec`` in web).
"""

from __future__ import annotations

from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from course_management.mail_payloads import (
    registration_confirmation_course_context,
    registration_confirmation_urls,
    registration_email,
)
from course_management.package_mail import mail_idempotency_key, send_package_mail
from courses.models.cohort import CourseRegistration, RegistrationCampaign
from courses.services import registration_flow as flow

RECOVERED_PURPOSE = "course-registration-recovered"


def _mail_context(registration) -> dict:
    campaign = registration.campaign
    course = registration.course or campaign.current_course
    urls = registration_confirmation_urls(campaign, course, token="")
    course_context = registration_confirmation_course_context(course)
    return {
        "course_title": course_context["course_title"] or campaign.title,
        "course_url": urls["course_url"] or urls["registration_url"],
        "start_date": course_context["course_start_date"],
        "requires_approval": flow.campaign_requires_approval(campaign),
    }


def send_recovered_mail(registration, *, to: str | None = None, key_suffix: str = "") -> None:
    """One apology mail through Relay (``send_package_mail``), idempotent per registration."""

    email = to or registration_email(registration)
    if not email:
        return
    send_package_mail(
        purpose=RECOVERED_PURPOSE,
        to=email,
        context=_mail_context(registration),
        idempotency_key=mail_idempotency_key(
            "course-registration-recovered", str(registration.pk), key_suffix
        ),
        category="email_course_updates",
        user=registration.user,
    )


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument("--tokens-file", help="One raw confirm-link token per line.")
        parser.add_argument("--apply", action="store_true", help="Do the work (default: dry-run).")
        parser.add_argument("--no-mail", action="store_true", help="Complete without mailing.")
        parser.add_argument("--verify", action="store_true", help="Re-query and count results.")
        parser.add_argument(
            "--send-sample-to",
            metavar="ADDRESS",
            help="Send the recovery mail for one real registration to this address only.",
        )

    def handle(self, *args, **options):
        if options["send_sample_to"]:
            return self._sample(options["send_sample_to"])
        if not options["tokens_file"]:
            raise CommandError("--tokens-file or --send-sample-to is required")
        with open(options["tokens_file"], encoding="utf-8") as handle:
            tokens = [line.strip() for line in handle if line.strip()]
        self._run(
            tokens, apply=options["apply"], mail=not options["no_mail"], verify=options["verify"]
        )

    def _sample(self, address: str) -> None:
        registration = (
            CourseRegistration.objects.select_related("campaign", "course", "user")
            .filter(campaign__in=RegistrationCampaign.objects.filter(is_active=True))
            .order_by("-pk")
            .first()
        )
        if registration is None:
            raise CommandError("no registration to build a sample from")
        # The key carries the address, and the recipient is overridden: nobody
        # but ADDRESS receives it, and the registrant's own address never does.
        send_recovered_mail(
            registration, to=address, key_suffix="sample-" + address.replace("@", "-at-")
        )
        self.stdout.write("sample mail queued: 1 (to the given address only)")

    def _run(self, tokens: list[str], *, apply: bool, mail: bool, verify: bool) -> None:
        now = timezone.now()
        stats: Counter[str] = Counter()
        stats["tokens"] = len(tokens)
        seen_people: set[tuple[int, str]] = set()
        processed = []
        for token in dict.fromkeys(tokens):
            stats["unique_tokens"] += 1
            pending = flow.pending_for_token(token)
            if pending is None:
                stats["skipped_unknown_token"] += 1
                continue
            identity = (pending.campaign_id, pending.email_normalized)
            if identity in seen_people:
                stats["skipped_duplicate_person"] += 1
                continue
            seen_people.add(identity)
            stats["unique_people"] += 1
            if pending.completed_at is not None:
                stats["skipped_already_completed"] += 1
                continue
            if pending.expires_at <= now:
                stats["skipped_expired"] += 1
                continue
            if not pending.campaign.is_active:
                stats["skipped_campaign_inactive"] += 1
                continue
            if flow.existing_registration(pending.campaign, email=pending.email_normalized):
                stats["skipped_already_registered"] += 1
                continue
            stats["eligible"] += 1
            if not apply:
                continue
            try:
                completion = flow.complete_pending_registration(pending, send_registered=False)
            except Exception:  # noqa: BLE001 - count it, keep going, never print details
                stats["failed"] += 1
                continue
            stats["completed"] += 1
            processed.append(pending.pk)
            if mail and completion.created_registration:
                try:
                    with transaction.atomic():
                        send_recovered_mail(completion.registration)
                    stats["mailed"] += 1
                except Exception:  # noqa: BLE001
                    stats["mail_failed"] += 1
        mode = "APPLY" if apply else "DRY-RUN"
        self.stdout.write(f"{mode} " + " ".join(f"{k}={v}" for k, v in sorted(stats.items())))
        if verify and processed:
            from courses.models.pending_registration import PendingCourseRegistration

            done = PendingCourseRegistration.objects.filter(
                pk__in=processed, completed_at__isnull=False, registration__isnull=False
            ).count()
            self.stdout.write(
                f"VERIFY processed={len(processed)} completed_with_registration={done}"
            )
