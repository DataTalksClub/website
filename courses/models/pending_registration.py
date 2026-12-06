"""A new visitor's registration that waits for its email to be confirmed.

Owner decision 2026-12-06: a person without an account registers (or applies)
with one form on the course page -- email, profile, newsletter agreement and,
for an application course, its questions.  Nothing account- or
registration-shaped exists until the emailed link is confirmed (spec 04: "no
anonymous ``CourseRegistration`` is created before verification"), so the
submitted answers wait here.  The emailed link carries only an opaque random
token; the row holds its SHA-256, so neither the address nor the answers ever
appear in a URL or an access log, and the link works on any device.
"""

from django.db import models


class PendingCourseRegistration(models.Model):
    campaign = models.ForeignKey(
        "courses.RegistrationCampaign",
        on_delete=models.CASCADE,
        related_name="pending_registrations",
    )
    email = models.EmailField(help_text="The address exactly as typed.")
    email_normalized = models.EmailField(db_index=True)
    token_hash = models.CharField(max_length=64, unique=True)
    payload = models.JSONField(
        default=dict,
        help_text="The submitted answers (profile, questions, newsletter box).",
    )
    send_count = models.PositiveSmallIntegerField(default=0)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)
    registration = models.ForeignKey(
        "courses.CourseRegistration",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"pending registration {self.pk} for {self.campaign_id}"
