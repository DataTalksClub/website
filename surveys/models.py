"""First-party reusable surveys.

A survey keeps an editable draft definition and an append-only list of frozen
published versions. A response belongs to the version it was answered against
and carries no account, email address, IP address or user agent: guests are
never given a fabricated identity.
"""

import uuid

from django.db import models
from django.utils import timezone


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
