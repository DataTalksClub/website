"""Recover pending course registrations whose confirm POST hit a 500 error."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from course_management.package_mail import mail_idempotency_key
from courses.models.cohort import CourseRegistration, RegistrationCampaign
from courses.services.registration_flow import (
    _account_for_email,
    complete_pending_registration,
    existing_registration,
    pending_for_token,
    send_recovered_mail,
)


@dataclass
class RecoverySummary:
    apply: bool
    tokens_read: int = 0
    unique_tokens: int = 0
    usable: int = 0
    completed: int = 0
    mailed: int = 0
    skipped_not_found: int = 0
    skipped_already_completed: int = 0
    skipped_expired: int = 0
    skipped_inactive_campaign: int = 0
    skipped_already_registered: int = 0
    skipped_duplicate_token: int = 0
    skipped_duplicate_person: int = 0


def _read_tokens(tokens_file: str) -> list[str]:
    path = Path(tokens_file)
    if not path.is_file():
        raise CommandError(f"Tokens file not found: {tokens_file}")
    tokens: list[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        token = raw_line.strip()
        if token:
            tokens.append(token)
    return tokens


def _sample_campaign(tokens_file: str, now) -> RegistrationCampaign:
    if tokens_file:
        for token in _read_tokens(tokens_file):
            pending = pending_for_token(token)
            if (
                pending is not None
                and pending.completed_at is None
                and pending.campaign.is_active
                and pending.expires_at > now
            ):
                return pending.campaign
    campaign = (
        RegistrationCampaign.objects.filter(is_active=True).select_related("current_course").first()
    )
    if campaign is None:
        raise CommandError("No active registration campaign found for sample send.")
    return campaign


class Command(BaseCommand):
    help = "Complete usable pending registrations from a tokens file and send recovery mail."

    def add_arguments(self, parser):
        parser.add_argument(
            "--tokens-file",
            default="",
            help="Path to a newline-delimited file of pending registration tokens.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Complete usable pending registrations and queue recovery mail (dry-run by default).",
        )
        parser.add_argument(
            "--no-mail",
            action="store_true",
            help="When --apply is set, complete registrations without queuing recovery mail.",
        )
        parser.add_argument(
            "--send-sample-to",
            default="",
            help="Send a single sample recovery email to this address without completing any row.",
        )

    def handle(self, *args, **options):
        now = timezone.now()
        tokens_file = (options["tokens_file"] or "").strip()
        apply = bool(options["apply"])
        no_mail = bool(options["no_mail"])
        sample_to = (options["send_sample_to"] or "").strip()

        if sample_to:
            if apply:
                raise CommandError("--send-sample-to cannot be combined with --apply.")
            campaign = _sample_campaign(tokens_file, now)
            sample_registration = CourseRegistration(
                pk=0,
                campaign=campaign,
                course=campaign.current_course,
                email=sample_to,
            )
            send_recovered_mail(
                sample_registration,
                to_email=sample_to,
                idempotency_key=mail_idempotency_key(
                    "course-registration-recovered-sample",
                    str(campaign.pk),
                    now.strftime("%Y%m%d%H%M%S%f"),
                ),
            )
            self.stdout.write("Sample sent: 1")
            return

        if not tokens_file:
            raise CommandError("--tokens-file is required unless --send-sample-to is used.")

        tokens = _read_tokens(tokens_file)
        summary = RecoverySummary(apply=apply, tokens_read=len(tokens))
        seen_tokens: set[str] = set()
        seen_identities: set[tuple[int, str]] = set()

        for token in tokens:
            if token in seen_tokens:
                summary.skipped_duplicate_token += 1
                continue
            seen_tokens.add(token)
            summary.unique_tokens += 1

            pending = pending_for_token(token)
            if pending is None:
                summary.skipped_not_found += 1
                continue
            if pending.completed_at is not None:
                summary.skipped_already_completed += 1
                continue
            if not pending.campaign.is_active:
                summary.skipped_inactive_campaign += 1
                continue
            if pending.expires_at <= now:
                summary.skipped_expired += 1
                continue

            identity = (pending.campaign_id, pending.email_normalized)
            if identity in seen_identities:
                summary.skipped_duplicate_person += 1
                continue

            user = _account_for_email(pending.email_normalized)
            if existing_registration(pending.campaign, user=user, email=pending.email_normalized):
                summary.skipped_already_registered += 1
                continue

            seen_identities.add(identity)
            summary.usable += 1

            if not apply:
                continue

            completion = complete_pending_registration(pending, now=now, send_registered=False)
            if completion.created_registration:
                summary.completed += 1
                if not no_mail:
                    send_recovered_mail(completion.registration)
                    summary.mailed += 1
            else:
                summary.skipped_already_registered += 1

        self._write_summary(summary)

    def _write_summary(self, summary: RecoverySummary) -> None:
        mode = "apply" if summary.apply else "dry-run"
        lines = [
            f"Mode: {mode}",
            f"Tokens read: {summary.tokens_read}",
            f"Unique tokens: {summary.unique_tokens}",
            f"Usable: {summary.usable}",
            f"Completed: {summary.completed}",
            f"Mailed: {summary.mailed}",
            f"Skipped (not found): {summary.skipped_not_found}",
            f"Skipped (already completed): {summary.skipped_already_completed}",
            f"Skipped (expired): {summary.skipped_expired}",
            f"Skipped (inactive campaign): {summary.skipped_inactive_campaign}",
            f"Skipped (already registered): {summary.skipped_already_registered}",
            f"Skipped (duplicate token): {summary.skipped_duplicate_token}",
            f"Skipped (duplicate person): {summary.skipped_duplicate_person}",
        ]
        self.stdout.write("\n".join(lines))
