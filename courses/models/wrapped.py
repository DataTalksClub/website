import secrets

from django.contrib.auth import get_user_model
from django.db import models
from django.db.models import Q
from django.utils import timezone

User = get_user_model()


class WrappedStatistics(models.Model):
    """Pre-calculated statistics for DataTalks.Club Wrapped"""

    year = models.IntegerField(
        unique=True, help_text="The year for which statistics are calculated"
    )

    # Control flags
    is_visible = models.BooleanField(
        default=False, help_text="Whether to display this wrapped on the main page"
    )

    # Platform-wide statistics
    total_participants = models.IntegerField(default=0)
    total_enrollments = models.IntegerField(default=0)
    total_course_registrations = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Course registration records created during the calendar year",
    )
    total_hours = models.FloatField(default=0)
    total_certificates = models.IntegerField(default=0)
    total_points = models.IntegerField(default=0)

    # Campaign controls.  Visibility shows the page; sharing lets members mint
    # share links; finality says the year is closed and the figures checked.
    # Until `is_final`, every page labels the numbers as "so far".
    sharing_enabled = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Whether members may create a public share link for their Wrapped",
    )
    is_final = models.BooleanField(
        default=False,
        db_default=False,
        help_text="The year is over and the figures are checked; otherwise pages say 'so far'",
    )
    data_through = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Activity up to this moment is included in the figures",
    )
    total_event_registrations = models.IntegerField(default=0, db_default=0)
    total_event_attendances = models.IntegerField(default=0, db_default=0)

    # Course popularity data (JSON field)
    course_stats = models.JSONField(
        default=list, help_text="List of courses with enrollment counts"
    )

    # Leaderboard data (JSON field, top 100)
    leaderboard = models.JSONField(default=list, help_text="Top 100 users by total score")

    # Metadata
    calculated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Wrapped Statistics"
        verbose_name_plural = "Wrapped Statistics"
        ordering = ["-year"]

    def __str__(self):
        if self.is_visible:
            visibility_label = "Visible"
        else:
            visibility_label = "Hidden"
        return f"Wrapped {self.year} ({visibility_label})"


class UserWrappedStatistics(models.Model):
    """Pre-calculated statistics for individual user wrapped pages"""

    wrapped = models.ForeignKey(
        WrappedStatistics, on_delete=models.CASCADE, related_name="user_statistics"
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        # D5.1: cb_coursework.UserWrappedStatistics claims the bare
        # "wrapped_statistics" accessor; nothing site-side reads the
        # reverse relation, so the site table's accessor is prefixed.
        related_name="site_wrapped_statistics",
    )

    # User statistics
    total_points = models.IntegerField(default=0)
    total_hours = models.FloatField(default=0)
    homework_count = models.IntegerField(default=0)
    project_count = models.IntegerField(default=0)
    peer_reviews_given = models.IntegerField(default=0)
    learning_in_public_count = models.IntegerField(default=0)
    faq_contributions_count = models.IntegerField(default=0)
    certificates_earned = models.IntegerField(default=0)
    events_registered = models.IntegerField(default=0, db_default=0)
    events_attended = models.IntegerField(default=0, db_default=0)

    # Courses data (JSON field)
    courses = models.JSONField(default=list, help_text="List of courses with scores")

    # Rank
    rank = models.IntegerField(null=True, blank=True)

    # Display name
    display_name = models.CharField(max_length=200, blank=True)

    # Metadata
    calculated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "User Wrapped Statistics"
        verbose_name_plural = "User Wrapped Statistics"
        unique_together = [["wrapped", "user"]]
        ordering = ["rank"]

    def __str__(self):
        return f"{self.display_name} - Wrapped {self.wrapped.year}"


def _new_share_token() -> str:
    return secrets.token_urlsafe(24)


class WrappedShare(models.Model):
    """A member's opt-in, revocable public link to their own Wrapped.

    Kept apart from `UserWrappedStatistics`, whose rows are deleted and rebuilt
    on every recalculation: a share must survive a recalculation.  Stopping
    sharing sets `revoked_at`; sharing again creates a new row with a new
    token, so a link that was revoked can never come back.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="wrapped_shares")
    year = models.IntegerField()
    token = models.CharField(max_length=64, unique=True, default=_new_share_token, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "year"],
                condition=Q(revoked_at__isnull=True),
                name="wrapped_share_one_active_per_user_year",
            )
        ]

    def __str__(self):
        return f"Wrapped {self.year} share #{self.pk}"

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None

    def revoke(self) -> None:
        if self.revoked_at is None:
            self.revoked_at = timezone.now()
            self.save(update_fields=["revoked_at"])


class WrappedShareCount(models.Model):
    """Daily campaign totals with no member, visitor or share token."""

    class Metric(models.TextChoices):
        CLICK = "click", "Share button clicks"
        DOWNLOAD = "download", "Card PNG deliveries"
        PLAY = "play", "Public recap views"

    class Channel(models.TextChoices):
        X = "x", "X"
        LINKEDIN = "linkedin", "LinkedIn"
        DIRECT = "direct", "Direct / unattributed"

    year = models.IntegerField()
    day = models.DateField()
    metric = models.CharField(max_length=8, choices=Metric)
    channel = models.CharField(max_length=8, choices=Channel)
    count = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["year", "day", "metric", "channel"],
                name="wrapped_share_count_daily_bucket",
            )
        ]

    def __str__(self):
        return f"Wrapped {self.year} {self.day} {self.metric}/{self.channel}"
