"""The shared onboarding engine's records (issue #670, workstream W2a).

Every signup completes the person's DataTalks.Club profile (intake 2955fb98:
a short bio and optional links), saved on ``LearnerProfile`` once the emailed
link is confirmed. The removed entrance-questionnaire answers (who they were,
what they did, where they worked or studied) were copied into an empty bio by
a data migration and then dropped; nothing reads or writes them anymore.

``PendingIntent`` is one requested action (join Slack, subscribe to the
newsletter, and later register for an event or a course, get a download)
waiting for its email to be confirmed.  The emailed link carries only an
opaque random token; the row stores its SHA-256, so neither the address nor
the profile details appear in a URL or an access log.  The action's own handler
(``onboarding.registry``) validates the opaque ``context`` when the intent is
created and completes it after the confirmation click, exactly once.
"""

from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models


class PendingIntent(models.Model):
    """One requested action waiting for (or done after) email confirmation."""

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    action = models.CharField(
        max_length=32,
        help_text="The registered handler kind (slack, newsletter, event, course, ...).",
    )
    context = models.JSONField(
        default=dict,
        blank=True,
        help_text="Opaque, handler-validated context: event/cohort/download ids, partner code.",
    )
    answers = models.JSONField(
        default=dict,
        blank=True,
        help_text="Action-specific answers; cleared when the intent completes.",
    )
    entrance = models.JSONField(
        default=dict,
        blank=True,
        help_text=("Questionnaire profile details waiting for confirmation; moved to the account."),
    )
    newsletter_consent = models.BooleanField(
        default=False,
        help_text="The visitor explicitly ticked the separate newsletter box.",
    )
    consented_at = models.DateTimeField(null=True, blank=True)
    email = models.EmailField(help_text="The address exactly as typed.")
    email_normalized = models.EmailField(db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="onboarding_intents",
        help_text="The signed-in starter, or the account the confirmation resolved to.",
    )
    token_hash = models.CharField(max_length=64, unique=True)
    send_count = models.PositiveSmallIntegerField(default=0)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    verified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When an emailed confirmation click proved the address.",
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    result_url = models.CharField(max_length=500, blank=True)
    result_message = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["action", "email_normalized"])]

    def __str__(self) -> str:
        return f"onboarding-intent:{self.pk} ({self.action})"
