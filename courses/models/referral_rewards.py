"""Optional milestone rewards for a cohort's personal invite links.

Staff give a cohort one :class:`ReferralRewardSet`, scoped to the registration
campaign that cohort registers through.  It holds :class:`ReferralReward` rows,
each one a threshold of verified invites plus what it unlocks: a seat at a
referral-gated event or a protected download.  Two rewards may share a
threshold, and rewards add up: a learner at 10 has every reward up to 10.

Nothing here stores progress.  Each read counts verified invites through
``courses.services.referral_progress``, the same count the event gate and the
invite link show.  A reward's bytes stay in the database (``file_bytes``) and
leave only through the authenticated download view, never a public URL.
"""

from __future__ import annotations

from django.core.validators import MinValueValidator
from django.db import models

from courses.models.cohort import Cohort, RegistrationCampaign

#: The largest reward file accepted.  A workbook PDF is a few MB; this keeps a
#: mistaken upload from bloating the row the download view reads.
MAX_REWARD_FILE_BYTES = 40 * 1024 * 1024


class ReferralRewardSet(models.Model):
    cohort = models.OneToOneField(
        Cohort,
        on_delete=models.CASCADE,
        related_name="referral_reward_set",
        help_text="The exact cohort whose verified invites unlock these rewards.",
    )
    campaign = models.ForeignKey(
        RegistrationCampaign,
        on_delete=models.PROTECT,
        related_name="referral_reward_sets",
        help_text="The registration campaign that invitees register through for this cohort.",
    )
    published = models.BooleanField(
        default=False,
        help_text=(
            "Show the rewards to learners. Until then only staff see them, "
            "marked as a preview."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "referral reward set"

    def __str__(self) -> str:
        return f"referral rewards for cohort {self.cohort_id}"


class ReferralReward(models.Model):
    class Kind(models.TextChoices):
        EVENT = "event", "Event seat"
        DOWNLOAD = "download", "Digital download"

    reward_set = models.ForeignKey(
        ReferralRewardSet, on_delete=models.CASCADE, related_name="rewards"
    )
    threshold = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1)],
        help_text="Verified invites needed to unlock this reward.",
    )
    position = models.PositiveSmallIntegerField(
        default=0, help_text="Order among rewards that share a threshold."
    )
    kind = models.CharField(max_length=16, choices=Kind.choices)
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    event = models.ForeignKey(
        "events.Event",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=(
            "For an event reward: the event whose registration rule is this "
            "cohort's referral gate at this threshold. Empty until it is scheduled."
        ),
    )
    released = models.BooleanField(
        default=False,
        help_text=(
            "The reward is finished and may be delivered. Unreleased rewards "
            "show as 'being prepared'."
        ),
    )
    file_name = models.CharField(max_length=200, blank=True)
    file_content_type = models.CharField(max_length=100, blank=True)
    file_size = models.PositiveIntegerField(null=True, blank=True)
    file_sha256 = models.CharField(max_length=64, blank=True)
    file_uploaded_at = models.DateTimeField(null=True, blank=True)
    file_bytes = models.BinaryField(null=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["threshold", "position", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind="event") | models.Q(event__isnull=True),
                name="courses_referral_reward_event_only_for_event_kind",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.title} at {self.threshold} invites"

    @property
    def has_file(self) -> bool:
        return bool(self.file_size)

    def set_file(self, *, name: str, content_type: str, data: bytes) -> None:
        """Store ``data`` as this reward's file (saved by the caller)."""

        import hashlib

        from django.core.exceptions import ValidationError
        from django.utils import timezone

        if self.kind != self.Kind.DOWNLOAD:
            raise ValidationError("Only a download reward has a file.")
        if not data:
            raise ValidationError("The file is empty.")
        if len(data) > MAX_REWARD_FILE_BYTES:
            raise ValidationError(f"The file is larger than {MAX_REWARD_FILE_BYTES} bytes.")
        self.file_name = name.rsplit("/", 1)[-1][:200]
        self.file_content_type = (content_type or "application/octet-stream")[:100]
        self.file_size = len(data)
        self.file_sha256 = hashlib.sha256(data).hexdigest()
        self.file_uploaded_at = timezone.now()
        self.file_bytes = data
