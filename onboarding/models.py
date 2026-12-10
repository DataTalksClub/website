"""The shared onboarding engine's records (issue #670, workstream W2a).

``EntranceAnswers`` is the person's one current answer set for the entrance
questionnaire (who they are, what they do, where they work or study).  Every
signup asks it once; a later Slack request, event, course or download reuses
it instead of asking again.

``PendingIntent`` is one requested action (join Slack, subscribe to the
newsletter, and later register for an event or a course, get a download)
waiting for its email to be confirmed.  The emailed link carries only an
opaque random token; the row stores its SHA-256, so neither the address nor
the answers appear in a URL or an access log.  The action's own handler
(``onboarding.registry``) validates the opaque ``context`` when the intent is
created and completes it after the confirmation click, exactly once.
"""

from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models


class EntranceAnswers(models.Model):
    """One current entrance-questionnaire answer set per account."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="entrance_answers",
    )
    who = models.CharField(max_length=500)
    what = models.TextField(max_length=2000)
    work = models.CharField(
        max_length=500,
        blank=True,
        help_text="Where the person works or studies; blank only when not working.",
    )
    not_working = models.BooleanField(
        default=False,
        help_text="The explicit 'not currently working or studying' answer.",
    )
    answered_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "entrance questionnaire answers"
        verbose_name_plural = "entrance questionnaire answers"

    def __str__(self) -> str:
        return f"entrance-answers:{self.pk}"

    @property
    def work_answer(self) -> str:
        """The 'where do you work' answer as one line (the Slack request's field)."""

        if self.not_working:
            detail = self.work.strip()
            return f"Not currently working ({detail})" if detail else "Not currently working"
        return self.work.strip()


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
        help_text="Questionnaire answers waiting for confirmation; moved to the account.",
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
