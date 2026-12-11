"""The daily operator digest of new course registrations (one row per Berlin day)."""

from django.db import models


class RegistrationDigest(models.Model):
    """One operator digest decision per Europe/Berlin date.

    The unique ``date`` makes the daily send idempotent: a re-run, a retried
    job or two overlapping workers can never record or queue a second digest
    for the same day. Each row's window starts where the previous one ended,
    and ``registration_ids`` / ``pending_ids`` / ``intent_ids`` record exactly
    which registrations and still-unconfirmed sign-ups (legacy pending rows
    and onboarding course intents) it counted, so the next window (which
    overlaps slightly to catch late commits) never counts them again, and a
    sign-up counted as unconfirmed is not counted a second time when its
    confirm click creates the registration. An empty window is recorded as
    ``skipped_empty`` and sends nothing.
    """

    class Status(models.TextChoices):
        SENT = "sent", "Sent"
        SKIPPED_EMPTY = "skipped_empty", "Skipped (no new registrations)"

    date = models.DateField(unique=True)
    status = models.CharField(max_length=20, choices=Status.choices)
    window_start = models.DateTimeField()
    window_end = models.DateTimeField()
    total_count = models.PositiveIntegerField(default=0)
    confirmed_count = models.PositiveIntegerField(default=0)
    unconfirmed_count = models.PositiveIntegerField(default=0)
    course_count = models.PositiveIntegerField(default=0)
    registration_ids = models.JSONField(default=list, blank=True)
    pending_ids = models.JSONField(default=list, blank=True)
    intent_ids = models.JSONField(default=list, blank=True)
    recipient_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date"]

    def __str__(self) -> str:
        return f"registration digest {self.date} ({self.status})"
