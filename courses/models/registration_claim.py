"""A signed-in learner's request to claim registrations made under another address.

A course registration belongs to the address it was made with.  A learner who
registered with address A and later signs in with an account whose address is
B sees no registration and no approval (``courses.registration_wall``).  The
claim is the self-service way across: the account asks for address A, a link
goes to A, and opening that link while signed in to the same account moves
A's registrations onto the account (``courses.services.registration_claim``).

One row per request.  The emailed link carries only an opaque random token;
the row holds its SHA-256.  The row is also the rate-limit ledger (requests
per account and per target address) and the record of the outcome.  Rules
and operations: ``_docs/runbooks/registration-claim.md``.
"""

from django.conf import settings
from django.db import models


class RegistrationClaim(models.Model):
    class Outcome(models.TextChoices):
        # Still waiting for the link to be opened (or it expired unused).
        REQUESTED = "requested", "Link requested"
        # No registration under the address (or it got its daily emails): no email was sent.
        NOT_SENT = "not_sent", "No link sent"
        COMPLETED = "completed", "Registrations moved to the account"
        REFUSED = "refused", "Refused: the address has its own account with coursework"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="registration_claims",
        help_text="The signed-in account that asked; only it can use the link.",
    )
    email_normalized = models.EmailField(
        db_index=True,
        help_text="The address the registrations were made with (the link goes there).",
    )
    token_hash = models.CharField(max_length=64, unique=True)
    outcome = models.CharField(max_length=16, choices=Outcome.choices, default=Outcome.REQUESTED)
    expires_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)
    moved_registration_ids = models.JSONField(
        default=list,
        blank=True,
        help_text="Registration ids this claim moved or whose approval it carried over.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"], name="courses_regclaim_user_dt_idx"),
        ]

    def __str__(self) -> str:
        return f"registration claim {self.pk} by user {self.user_id} ({self.outcome})"
