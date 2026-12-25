"""Staff read and upsert services for per-course certificate templates."""

from __future__ import annotations

import hashlib
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction

from courses.models.certificate import CertificateSigner, CertificateTemplate
from courses.models.cohort import Cohort, Course
from courses.models.project import Project

WRITABLE_FIELDS = (
    "banner_template",
    "banner_size",
    "url_base",
    "s3_bucket",
    "cloudfront_distribution_id",
    "date_timezone",
)
# The cohort's own instructor; accepted only when the slug names a cohort.
SIGNER_FIELDS = ("instructor_name", "instructor_title", "signature_image")


class CertificateTemplateError(Exception):
    """Domain error mapped to HTTP status codes by management_api."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def _resolve(slug: str) -> tuple[Course, Cohort | None]:
    course = Course.objects.filter(slug=slug).first()
    if course is not None:
        return course, None
    cohort = Cohort.objects.select_related("course").filter(slug=slug).first()
    if cohort is None:
        raise CertificateTemplateError(404, "unknown_course", "Course was not found.")
    return cohort.course, cohort


def _serialize_signer(cohort: Cohort) -> dict[str, Any] | None:
    signer = CertificateSigner.objects.filter(cohort=cohort).first()
    if signer is None:
        return None
    return {
        "instructor_name": signer.instructor_name,
        "instructor_title": signer.instructor_title,
        "signature_sha256": hashlib.sha256(signer.signature_image.encode()).hexdigest(),
    }


def _serialize(
    template: CertificateTemplate, course: Course, cohort: Cohort | None
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "course": course.slug,
        "course_title": course.title,
        **{field: getattr(template, field) for field in WRITABLE_FIELDS},
        "cohort": None,
        "last_project_deadline": None,
    }
    if cohort is not None:
        deadlines = list(
            Project.objects.filter(course=cohort)
            .order_by("-submission_due_date")
            .values_list("submission_due_date", flat=True)[:1]
        )
        result["cohort"] = {
            "slug": cohort.slug,
            "title": cohort.title,
            "year": cohort.year,
            # Same layout the legacy pipeline used: <family>/<year>/<hash>.pdf
            "s3_prefix": f"{course.slug}/{cohort.year}",
            "signer": _serialize_signer(cohort),
        }
        if deadlines:
            result["last_project_deadline"] = deadlines[0].isoformat()
    return result


def read_certificate_template(
    payload: dict[str, Any], *, course_slug: str, context=None
) -> dict[str, Any]:
    del payload, context
    course, cohort = _resolve(course_slug)
    template = CertificateTemplate.objects.filter(course=course).first()
    if template is None:
        raise CertificateTemplateError(
            404, "no_certificate_template", "This course has no certificate template."
        )
    return _serialize(template, course, cohort)


def write_certificate_template(
    payload: dict[str, Any], *, course_slug: str, context=None
) -> dict[str, Any]:
    del context
    unknown = sorted(set(payload) - set(WRITABLE_FIELDS) - set(SIGNER_FIELDS))
    if unknown:
        raise CertificateTemplateError(400, "unknown_field", f"Unknown fields: {unknown}.")
    course, cohort = _resolve(course_slug)
    signer_values = {field: payload[field] for field in SIGNER_FIELDS if field in payload}
    if signer_values and cohort is None:
        raise CertificateTemplateError(
            400, "cohort_required", "Set the instructor on a cohort, not on the course."
        )
    template = CertificateTemplate.objects.filter(course=course).first() or CertificateTemplate(
        course=course
    )
    for field, value in payload.items():
        if not isinstance(value, str):
            raise CertificateTemplateError(400, "invalid_field", f"{field} must be a string.")
        if field in WRITABLE_FIELDS:
            setattr(template, field, value.strip())
    try:
        with transaction.atomic():
            template.full_clean()
            template.save()
            if signer_values and cohort is not None:
                signer = CertificateSigner.objects.filter(cohort=cohort).first()
                signer = signer or CertificateSigner(cohort=cohort)
                for field, value in signer_values.items():
                    setattr(signer, field, value.strip())
                signer.full_clean()
                signer.save()
    except ValidationError as exc:
        raise CertificateTemplateError(400, "validation_error", "; ".join(exc.messages)) from exc
    return _serialize(template, course, cohort)
