"""Campaign invitations: who invited whom, and what that earned.

Three rows hold the feature (the rules are in ``_docs/runbooks/referrals.md``):

* ``ReferralProgram`` -- one campaign's invitation settings. A campaign without
  a row runs no invitation program at all, which is every campaign's default.
* ``ReferralLink`` -- a member's personal invite link for one campaign, the
  alias they asked to show on the leaderboard, and the operator's exclusion
  switch.
* ``ReferralAttribution`` -- the invitee's side: which link a registration
  arrived through, and when it was credited.

A credit is a count, never a course point. Nothing here feeds
``Enrollment.total_score``, the academic leaderboard or Wrapped, and nothing
here sends email.
"""

import secrets

from django.db import models
from django.db.models import Q

from .cohort import CourseRegistration, RegistrationCampaign

#: Longest leaderboard alias. A name or a handle, not a paragraph.
REFERRAL_ALIAS_MAX_LENGTH = 40


def generate_referral_token() -> str:
    """A fresh opaque invite token: 128 random bits, encoding nothing."""

    return secrets.token_urlsafe(16)


class ReferralProgram(models.Model):
    campaign = models.OneToOneField(
        RegistrationCampaign,
        on_delete=models.CASCADE,
        related_name="referral_program",
    )
    is_enabled = models.BooleanField(
        default=False,
        help_text="Invite links resolve and confirmed registrations are credited.",
    )
    leaderboard_published = models.BooleanField(
        default=False,
        help_text="Show this campaign's invite leaderboard to everyone.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(is_enabled=True) | Q(leaderboard_published=False),
                name="courses_referralprogram_published_needs_enabled",
            ),
        ]

    def __str__(self):
        return f"Invitations for {self.campaign}"


class ReferralLink(models.Model):
    class AliasStatus(models.TextChoices):
        PENDING = "pending", "Pending review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    registration = models.OneToOneField(
        CourseRegistration,
        on_delete=models.CASCADE,
        related_name="referral_link",
        help_text="The member's own confirmed, approved registration in this campaign.",
    )
    program = models.ForeignKey(
        ReferralProgram,
        on_delete=models.CASCADE,
        related_name="links",
    )
    token = models.CharField(
        max_length=32,
        unique=True,
        editable=False,
        default=generate_referral_token,
        help_text="Opaque random value of the shareable link.",
    )
    alias = models.CharField(
        max_length=REFERRAL_ALIAS_MAX_LENGTH,
        blank=True,
        help_text="The name the member asked to show on the leaderboard.",
    )
    alias_status = models.CharField(
        max_length=8,
        choices=AliasStatus.choices,
        blank=True,
        default="",
        help_text="Review state of the alias; empty until the member opts in.",
    )
    alias_decided_at = models.DateTimeField(null=True, blank=True)
    excluded_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When an operator switched this member off: the link stops resolving "
            "and nothing more is credited."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    (Q(alias="") & Q(alias_status="")) | (~Q(alias="") & ~Q(alias_status=""))
                ),
                name="courses_referrallink_alias_and_status_together",
            ),
        ]

    def __str__(self):
        return f"Invite link for registration {self.registration_id}"


class ReferralAttribution(models.Model):
    registration = models.OneToOneField(
        CourseRegistration,
        on_delete=models.CASCADE,
        related_name="referral_attribution",
        help_text=(
            "The invitee's registration. One row per registration, so an invite "
            "is credited at most once."
        ),
    )
    link = models.ForeignKey(
        ReferralLink,
        on_delete=models.CASCADE,
        related_name="attributions",
        help_text="The invite link the registration arrived through.",
    )
    credited_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the invitee's registration was both email-confirmed and "
            "approved; empty while it still waits."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        state = "credited" if self.credited_at else "waiting"
        return f"Invite {state} for link {self.link_id}"
