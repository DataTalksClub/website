"""The daily staff digest of new course applications (one row per Berlin day)."""

from django.db import models


class ApplicationDigest(models.Model):
    """One staff digest decision per Europe/Berlin date.

    The unique ``date`` makes the daily send idempotent: a re-run, a retried
    job or two overlapping workers can never record or queue a second digest
    for the same day. Each row's window starts where the previous one ended,
    and ``application_ids`` records exactly which registrations it covered so
    the next window (which overlaps slightly to catch late commits) never
    repeats them. An empty window is recorded as ``skipped_empty`` and sends
    nothing.
    """

    class Status(models.TextChoices):
        SENT = "sent", "Sent"
        SKIPPED_EMPTY = "skipped_empty", "Skipped (no new applications)"

    date = models.DateField(unique=True)
    status = models.CharField(max_length=20, choices=Status.choices)
    window_start = models.DateTimeField()
    window_end = models.DateTimeField()
    application_count = models.PositiveIntegerField(default=0)
    course_count = models.PositiveIntegerField(default=0)
    application_ids = models.JSONField(default=list, blank=True)
    recipient_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date"]

    def __str__(self) -> str:
        return f"application digest {self.date} ({self.status})"
