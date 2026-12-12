"""First-party reusable surveys.

A survey keeps an editable draft definition and an append-only list of frozen
published versions. A response belongs to the version it was answered against
and never carries an IP address or user agent; guests are never given a
fabricated identity.  A response is anonymous unless its respondent chose
otherwise. A signed-in respondent's answers are linked to their account.
Guests can attach their answers later from the browser they submitted from.
Previously issued confirmation links still attach answers via the original
email address.
"""

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

#: The annual community survey: every edition of this series is listed on the
#: public ``/surveys/`` directory once it is published.
COMMUNITY_SERIES = "community-survey"


class Survey(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        OPEN = "open", "Open"
        CLOSED = "closed", "Closed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    slug = models.SlugField(max_length=80, unique=True)
    title = models.CharField(max_length=200)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    draft_definition = models.JSONField(default=dict, blank=True)
    requires_account = models.BooleanField(default=False)
    account_after_submit = models.BooleanField(default=False)
    # Edition awareness: surveys of one series (e.g. the annual community survey)
    # are separate editions; a historic edition is imported closed.
    series = models.SlugField(max_length=80, blank=True, default="")
    edition = models.CharField(max_length=40, blank=True, default="")
    # Aggregate results page. Raw responses are never published.
    results_public = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.title

    @property
    def live_version(self) -> "SurveyVersion | None":
        return self.versions.order_by("-number").first()


class SurveyVersion(models.Model):
    survey = models.ForeignKey(Survey, on_delete=models.PROTECT, related_name="versions")
    number = models.PositiveIntegerField()
    definition = models.JSONField()
    published_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-number"]
        constraints = [
            models.UniqueConstraint(fields=["survey", "number"], name="surveys_version_unique")
        ]

    def __str__(self) -> str:
        return f"{self.survey.slug} v{self.number}"


class SurveyResponse(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.ForeignKey(SurveyVersion, on_delete=models.PROTECT, related_name="responses")
    # Client-generated token making a double submit idempotent; not an identity.
    submission_token = models.UUIDField()
    answers = models.JSONField(default=dict)
    submitted_at = models.DateTimeField(default=timezone.now)
    # Set only when the respondent edits; submitted_at is never changed.
    updated_at = models.DateTimeField(null=True, blank=True)
    # SHA-256 of the private edit token; the token itself is never stored.
    # Null for imported historic rows, which are read-only to respondents.
    edit_token_digest = models.CharField(max_length=64, unique=True, null=True, blank=True)
    # Optional address kept on the response, for one declared purpose only.
    contact_email = models.EmailField(blank=True, default="")
    contact_purpose = models.CharField(max_length=20, blank=True, default="")
    # The respondent's account: set at once for a signed-in respondent, and on
    # the continuation or email confirmation for a guest.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="survey_responses",
    )
    # The public "your tree" page and its renders; unguessable, not the edit token.
    share_id = models.UUIDField(null=True, blank=True, unique=True)
    # Optional first name for the tree card (and a new account's first name).
    respondent_name = models.CharField(max_length=60, blank=True, default="")
    # The newsletter box was ticked; it counts only after the confirmation click.
    newsletter_requested = models.BooleanField(default=False)
    # When a guest response was attached or its legacy email link confirmed.
    confirmed_at = models.DateTimeField(null=True, blank=True)
    # The respondent ticked "Email me my tree certificate" (never pre-ticked).
    certificate_requested = models.BooleanField(default=False)
    # The name printed on that certificate, fixed at submit: a signed-in
    # respondent's profile full name, or what a signed-out one typed.  Private:
    # only the certificate link in their own email carries it, never the
    # public tree page or its share pictures.
    certificate_name = models.CharField(max_length=150, blank=True, default="")

    class Meta:
        ordering = ["-submitted_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["version", "submission_token"], name="surveys_response_token_unique"
            )
        ]
        indexes = [models.Index(fields=["version", "submitted_at"])]

    def __str__(self) -> str:
        return f"response {self.id}"
