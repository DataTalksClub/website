"""Deactivate unverified accounts older than 24 hours (dry-run by default).

Strictly scoped to newly created, unverified password signups that have never
signed in, have no staff/superuser privileges, no linked social account, no
verified EmailAddress, and no course registrations or enrollments.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db.models import Exists, OuterRef, QuerySet
from django.utils import timezone

from courses.models.cohort import CourseRegistration, Enrollment


def unverified_accounts_queryset(*, hours: int = 24, now: Any = None) -> QuerySet[Any]:
    """Return active, unverified accounts eligible for deactivation."""

    if hours < 1:
        raise ValueError("hours must be at least 1")
    cutoff = (now or timezone.now()) - timedelta(hours=hours)
    user_model = get_user_model()
    verified_email = EmailAddress.objects.filter(user_id=OuterRef("pk"), verified=True)
    social_account = SocialAccount.objects.filter(user_id=OuterRef("pk"))
    registration = CourseRegistration.objects.filter(user_id=OuterRef("pk"))
    enrollment = Enrollment.objects.filter(student_id=OuterRef("pk"))
    return (
        user_model.objects.filter(
            is_active=True,
            is_staff=False,
            is_superuser=False,
            last_login__isnull=True,
            date_joined__lte=cutoff,
        )
        .exclude(Exists(verified_email))
        .exclude(Exists(social_account))
        .exclude(Exists(registration))
        .exclude(Exists(enrollment))
        .order_by("pk")
    )


class Command(BaseCommand):
    help = "Deactivate unverified accounts older than 24 hours (dry-run by default)."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--hours",
            type=int,
            default=24,
            help="Minimum account age in hours before deactivation (default: 24).",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            default=False,
            help="Actually set is_active=False (omit for dry-run).",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        del args
        hours = int(options["hours"])
        if hours < 1:
            raise CommandError("--hours must be at least 1.")
        apply_changes = bool(options["apply"])
        queryset = unverified_accounts_queryset(hours=hours)
        count = queryset.count()
        if not apply_changes:
            self.stdout.write(
                f"Dry run: {count} unverified account(s) older than {hours}h would be deactivated."
            )
            return
        updated = queryset.update(is_active=False)
        self.stdout.write(f"Deactivated {updated} unverified account(s) older than {hours}h.")
