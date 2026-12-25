"""Count approved registrations their owner may be unable to reach (read-only).

A registration is found by the address it was made with.  It is out of reach
when its owner signs in with an account that has another address
(``_docs/runbooks/registration-claim.md``).  Whether one person holds two
addresses is not knowable from the data, so this reports the two groups in
which that can be the case, as aggregate counts only:

* approved registrations whose address matches no account at all;
* approved registrations whose address matches only accounts with no way to
  sign in again (no linked Google, GitHub or Slack and no password): the
  account the registration link created, which its owner cannot open except
  through "Forgot password".

It also counts the claims made so far by outcome.  Writes nothing.
"""

from collections import Counter

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db.models import Count

from courses.models import CourseRegistration
from courses.models.registration_claim import RegistrationClaim


def _normalized(email: str) -> str:
    return (email or "").strip().lower()


def address_sets() -> tuple[set[str], set[str]]:
    """Every account address, and those of accounts that can be signed in to.

    Each table is read once and matched in memory: a case-insensitive lookup
    per registration would scan the account table tens of thousands of times.
    """

    linked = set(SocialAccount.objects.values_list("user_id", flat=True).distinct())
    known: set[str] = set()
    usable: set[str] = set()
    usable_ids: set[int] = set()
    for pk, email, password in get_user_model().objects.values_list("pk", "email", "password"):
        known.add(_normalized(email))
        if pk in linked or (password and not password.startswith("!")):
            usable_ids.add(pk)
            usable.add(_normalized(email))
    for user_id, email in EmailAddress.objects.values_list("user_id", "email"):
        known.add(_normalized(email))
        if user_id in usable_ids:
            usable.add(_normalized(email))
    return known, usable


class Command(BaseCommand):
    help = "Report (read-only) approved registrations whose address has no usable account."

    def handle(self, *args, **options):
        known, usable = address_sets()
        totals: Counter[tuple[str, str]] = Counter()
        campaigns: set[str] = set()
        rows = CourseRegistration.objects.filter(
            status=CourseRegistration.Status.APPROVED
        ).values_list(
            "email_normalized",
            "campaign__slug",
            "campaign__requires_approval",
            "course__requires_registration_approval",
        )
        for email, slug, campaign_gated, cohort_gated in rows.iterator():
            groups = ["all offers"]
            if campaign_gated or cohort_gated:
                groups += ["approval-gated offers (application reviewed)", f"campaign:{slug}"]
                campaigns.add(slug)
            for group in groups:
                totals[group, "approved"] += 1
                if email not in known:
                    totals[group, "no_account"] += 1
                elif email not in usable:
                    totals[group, "unusable"] += 1

        self.stdout.write("Approved course registrations (aggregate counts, no identities)")
        for label in ("approval-gated offers (application reviewed)", "all offers"):
            self.stdout.write(f"{label}:")
            self.stdout.write(f"  approved registrations: {totals[label, 'approved']}")
            self.stdout.write(f"  address matches no account: {totals[label, 'no_account']}")
            self.stdout.write(
                f"  address matches only accounts with no sign-in method: "
                f"{totals[label, 'unusable']}"
            )

        self.stdout.write("Approval-gated, by campaign: approved / no account / no sign-in method")
        for slug in sorted(campaigns):
            group = f"campaign:{slug}"
            self.stdout.write(
                f"  {slug}: {totals[group, 'approved']} / "
                f"{totals[group, 'no_account']} / {totals[group, 'unusable']}"
            )

        self.stdout.write("Registration claims by outcome:")
        outcomes = dict(
            RegistrationClaim.objects.values("outcome")
            .annotate(count=Count("pk"))
            .values_list("outcome", "count")
        )
        for outcome in RegistrationClaim.Outcome:
            self.stdout.write(f"  {outcome.value}: {outcomes.get(outcome.value, 0)}")
