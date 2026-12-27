"""Per-course certificate template configuration.

One row per course family says how that course's certificates are rendered and
published.  The rendering engine is the Banner Generator
(``AI-Shipping-Labs/banner-generator``); ``banner_template`` names one of its
bundled certificate templates.  Everything that differs between two cohorts of
the same course is the cohort's own: title, year and date come from the cohort
and its project deadlines, the instructor from its ``CertificateSigner``.
"""

from __future__ import annotations

import base64
from zoneinfo import available_timezones

from django.core.exceptions import ValidationError
from django.db import models

from courses.models.cohort import Course


class AutomatedCertificateIssue(models.Model):
    """One certificate the closeout queue issues: its state, attempts and last error.

    ``courses.services.certificate_queue`` owns the rows.  A certificate issued by hand has no
    row: its enrollment already holds a ``certificate_url``, so it is never queued.
    """

    class State(models.TextChoices):
        PENDING = "pending", "Pending"
        FAILED = "failed", "Failed, will be retried"
        SKIPPED = "skipped", "Skipped"
        ISSUED = "issued", "Issued"

    project = models.ForeignKey("courses.Project", on_delete=models.CASCADE)
    enrollment = models.OneToOneField("courses.Enrollment", on_delete=models.CASCADE)
    certificate_url = models.URLField(max_length=1000, blank=True, default="", db_default="")
    # Rows written before the queue existed are all issued certificates.
    state = models.CharField(
        max_length=8, choices=State.choices, default=State.PENDING, db_default=State.ISSUED
    )
    attempts = models.PositiveIntegerField(default=0, db_default=0)
    last_error = models.CharField(max_length=128, blank=True, default="", db_default="")
    available_at = models.DateTimeField(null=True, blank=True)
    leased_until = models.DateTimeField(null=True, blank=True)
    failing_since = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["project", "available_at"],
                name="courses_cert_queue_idx",
                condition=~models.Q(state="issued"),
            )
        ]

    def __str__(self):
        return f"Certificate {self.state} for enrollment {self.enrollment_id}"


DEFAULT_CERTIFICATE_URL_BASE = "https://certificate.datatalks.club"
DEFAULT_CERTIFICATE_BUCKET = "certificate.datatalks.club"


COHORT_BANNER_TEMPLATE = "dtc-cohort-certificate"
# These layouts have one instructor's signature drawn into them.  On 24 Dec 2026 that put the
# wrong instructor on 52 Stock Markets Analytics certificates, so no course may use them.
FIXED_INSTRUCTOR_TEMPLATES = frozenset({"dtc-zoomcamp-certificate", "dtc-zoomcamp-certificate-sma"})
SIGNATURE_MAX_CHARS = 400_000


class CertificateSigner(models.Model):
    """Who signs one cohort's certificates.  There is no default: without it nothing is issued."""

    cohort = models.OneToOneField(
        "courses.Cohort", on_delete=models.CASCADE, related_name="certificate_signer"
    )
    instructor_name = models.CharField(max_length=200)
    instructor_title = models.CharField(
        max_length=100, help_text="Printed under the signature, for example Lead instructor."
    )
    signature_image = models.TextField(
        help_text="The signature as a data URI: data:image/png;base64,... or image/svg+xml."
    )

    def __str__(self):
        return f"{self.instructor_name} signs {self.cohort}"

    def clean(self):
        super().clean()
        header, _, encoded = self.signature_image.partition(";base64,")
        magic = {"data:image/png": b"\x89PNG\r\n", "data:image/svg+xml": b"<"}.get(header)
        try:
            content = base64.b64decode(encoded, validate=True)
        except ValueError:
            content = b""
        if magic is None or not content.lstrip().startswith(magic):
            raise ValidationError({"signature_image": "Use a base64 PNG or SVG data URI."})
        if len(self.signature_image) > SIGNATURE_MAX_CHARS:
            raise ValidationError({"signature_image": "The signature image is too large."})


class CertificateTemplate(models.Model):
    course = models.OneToOneField(
        Course, on_delete=models.CASCADE, related_name="certificate_template"
    )
    banner_template = models.SlugField(
        max_length=100,
        default=COHORT_BANNER_TEMPLATE,
        help_text="Banner Generator template name, for example dtc-cohort-certificate.",
    )
    banner_size = models.SlugField(
        max_length=50,
        default="zoomcamp-certificate",
        help_text="Banner Generator size key (zoomcamp-certificate is 1920x1080).",
    )
    url_base = models.URLField(
        default=DEFAULT_CERTIFICATE_URL_BASE,
        help_text="Public origin the issued PDFs are served from.",
    )
    s3_bucket = models.CharField(max_length=255, default=DEFAULT_CERTIFICATE_BUCKET)
    cloudfront_distribution_id = models.CharField(max_length=64, blank=True)
    date_timezone = models.CharField(
        max_length=64,
        default="Europe/Berlin",
        help_text="Timezone the last project deadline is converted to for the printed date.",
    )

    def __str__(self):
        return f"Certificate template for {self.course}"

    def clean(self):
        super().clean()
        if self.banner_template in FIXED_INSTRUCTOR_TEMPLATES:
            raise ValidationError(
                {"banner_template": "This layout has a fixed instructor signature drawn in."}
            )
        if self.date_timezone not in available_timezones():
            raise ValidationError({"date_timezone": "Unknown timezone."})
        if self.url_base.endswith("/"):
            raise ValidationError({"url_base": "Use an origin without a trailing slash."})
