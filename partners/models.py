"""Partner codes: campaign attribution and routing only, never an access grant."""

from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.db.models.functions import Upper


class PartnerCode(models.Model):
    """One partner campaign code.

    ``code`` is stored in its normalized upper-case form, so the plain unique
    constraint is case-insensitive. It is derived from ``partner_name`` when
    staff leave it blank and is immutable once created: shared links keep
    working. ``redemption_count`` is maintained only by
    :func:`partners.services.redeem` with a conditional update, so the limit
    holds under concurrency.
    """

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    partner_name = models.CharField(max_length=200)
    code = models.CharField(max_length=32, unique=True)
    destination = models.CharField(
        max_length=500,
        help_text="Site path the partner link opens, e.g. /courses/... or /community/slack/.",
    )
    expires_at = models.DateTimeField()
    max_redemptions = models.PositiveIntegerField(
        null=True, blank=True, help_text="Empty means unlimited."
    )
    redemption_count = models.PositiveIntegerField(default=0, editable=False)
    email_domain = models.CharField(
        max_length=253,
        blank=True,
        help_text="Optional: only addresses at this domain or its subdomains may redeem.",
    )
    is_disabled = models.BooleanField(default=False)
    disabled_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        permissions = (("manage_partner_codes", "Manage partner codes"),)
        constraints = (
            models.CheckConstraint(
                condition=Q(code=Upper("code")),
                name="partners_code_normalized_upper",
            ),
            models.CheckConstraint(
                condition=Q(max_redemptions__isnull=True) | Q(max_redemptions__gte=1),
                name="partners_code_limit_positive",
            ),
        )

    def __str__(self) -> str:
        return f"partner-code:{self.pk}"


class PartnerRedemption(models.Model):
    """One attributed use of a code.

    Stores the email domain only, never the address. ``user`` stays empty
    until the onboarding flow has a verified account; one user counts once
    per code, and one opaque ``intent_ref`` counts once per code.
    """

    code = models.ForeignKey(PartnerCode, on_delete=models.PROTECT, related_name="redemptions")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="partner_redemptions",
    )
    email_domain = models.CharField(max_length=253, blank=True)
    intent_ref = models.CharField(max_length=128, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = (
            models.UniqueConstraint(
                fields=("code", "user"),
                condition=Q(user__isnull=False),
                name="partners_redemption_once_per_user",
            ),
            models.UniqueConstraint(
                fields=("code", "intent_ref"),
                condition=~Q(intent_ref=""),
                name="partners_redemption_once_per_intent",
            ),
        )

    def __str__(self) -> str:
        return f"partner-redemption:{self.pk}"
