"""One course-registration verification state per normalized email address.

Intake 196ce58e: the address, not the registration, is what a confirmation
link proves.  A person who signs up for several courses gets one request to
confirm their email; the link confirms every registration still waiting on
that address, and once the address is confirmed later registrations do not
ask again.

``requested_at`` is when the last confirmation request went out for the
address, ``confirmed_at`` when its owner clicked one of our confirmation
links (``confirmed_by`` names which).  The row is also the per-address row
lock that keeps two concurrent registrations, or a registration and a
confirm click, from both deciding to mail.

This is not account ownership: a confirmed address never signs anybody in
and never links an account by itself (allauth ``EmailAddress`` stays the
account truth, see ``_docs/specs/email-verification-and-list-quality.md``).
"""

from django.db import models


class EmailVerification(models.Model):
    class Method(models.TextChoices):
        REGISTRATION_LINK = "registration_link", "Course registration link"
        PENDING_LINK = "pending_link", "New-visitor registration link"
        ACCOUNT_LINK = "account_link", "Account email confirmation link"
        BACKFILL = "backfill", "Earlier confirmation click (backfilled)"
        EVENT_LINK = "event_link", "Event registration link"
        DOWNLOAD_LINK = "download_link", "Download confirmation link"
        ONBOARDING_LINK = "onboarding_link", "Onboarding confirmation link"

    email_normalized = models.EmailField(unique=True)
    requested_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the last confirmation request was sent to this address.",
    )
    confirmed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the owner first clicked one of our confirmation links.",
    )
    confirmed_by = models.CharField(max_length=32, blank=True, choices=Method.choices)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "registration email verification"

    def __str__(self) -> str:
        state = "confirmed" if self.confirmed_at else "unconfirmed"
        return f"email verification {self.pk} ({state})"
