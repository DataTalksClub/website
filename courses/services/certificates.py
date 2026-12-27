"""Certificate generation for a cohort.

Graduates come from the site database (CMP history is already imported), the date printed is the
cohort's own ``certificate_date`` (else the deadline of its last project), the course name printed
is the cohort's ``certificate_course_name`` (else its title), the instructor and signature are
the cohort's ``CertificateSigner`` (nothing renders without one), the rendering is done by the
Banner Generator with the course's ``CertificateTemplate.banner_template``, and issued
PDFs/PNGs are published to the course's S3 bucket.  ``preview_certificate`` renders one
throwaway certificate (any name) and never touches S3, the enrollments, or CMP.
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any, TypedDict
from zoneinfo import ZoneInfo

import requests
from community_base.kernel.services import ServiceContext
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q

from core.audit import AuditWriteContext, record_audit_event
from core.models import AuditEvent
from courses.certificate_pages import certificate_page_url, recipient_name
from courses.models.certificate import CertificateSigner, CertificateTemplate
from courses.models.cohort import Cohort, Enrollment
from courses.models.project import Project
from courses.services.certificate_assets import compact_render
from courses.services.launch_validation import serialize_rows

CERT_WIDTH = 1920
CERT_HEIGHT = 1080
PREVIEW_URL = "https://www.youtube.com/watch?v=xvFZjo5PgG0"
# A certificate keeps its URL when it is issued again (new template, corrected name), so a
# cached copy must not outlive the object for long: browsers and the CDN recheck after 5 minutes.
CERT_CACHE_CONTROL = "public, max-age=300, must-revalidate"
INVALIDATION_BATCH = 3000  # CloudFront's limit of paths in one invalidation request

# A web request ends after about 76 seconds and one certificate takes about 16 (two renders), so
# only a few named certificates are rendered inside a request.  Everything else is queued.
MAX_IN_REQUEST = 3
NO_NAME_REASON = "no name on record"

RENDER_ATTEMPTS = 4
RENDER_RETRY_SECONDS = 3
RENDER_TRANSIENT_STATUSES = frozenset({429, 500, 502, 503, 504})

logger = logging.getLogger(__name__)


class CertificateError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Graduate:
    enrollment_id: int
    name: str
    certificate_id: str
    existing_url: str | None


def get_template(cohort: Cohort) -> CertificateTemplate:
    template = CertificateTemplate.objects.filter(course=cohort.course).first()
    if template is None:
        raise CertificateError(
            "no_certificate_template", "This course has no certificate template.", 404
        )
    return template


def last_project_deadline(cohort: Cohort):
    deadline = (
        Project.objects.filter(course=cohort)
        .order_by("-submission_due_date")
        .values_list("submission_due_date", flat=True)
        .first()
    )
    if deadline is None:
        raise CertificateError(
            "no_project_deadline", "The cohort has no projects, so there is no certificate date."
        )
    return deadline


def certificate_date(cohort: Cohort, template: CertificateTemplate) -> str:
    """The printed date as ``9 February 2026``.

    An operator-set ``Cohort.certificate_date`` wins; otherwise it is the last project's
    submission deadline in the template timezone.
    """
    if cohort.certificate_date is not None:
        day = cohort.certificate_date
        return f"{day.day} {day:%B %Y}"
    local = last_project_deadline(cohort).astimezone(ZoneInfo(template.date_timezone))
    return f"{local.day} {local:%B %Y}"


def certificate_course_name(cohort: Cohort) -> str:
    """The course name printed on the certificate: the cohort override, else its title."""
    return cohort.certificate_course_name.strip() or cohort.title


def get_signer(cohort: Cohort) -> CertificateSigner:
    signer = CertificateSigner.objects.filter(cohort=cohort).first()
    if signer is None:
        raise CertificateError(
            "certificate_signer_not_configured",
            f"{cohort.slug} has no certificate signer: set the instructor's name, title and "
            "signature with dtc certificates signer.",
            409,
        )
    return signer


def certificate_hash(email: str) -> str:
    """Same scheme as the legacy zoomcamp-scoring pipeline, so existing URLs keep resolving."""
    return hashlib.sha1((email + "_").lower().encode("utf-8")).hexdigest()  # noqa: S324


def qr_data_uri(url: str) -> str:
    import segno

    buffer = io.BytesIO()
    # The banner overlays a logo on the code and places it on a textured background.
    segno.make(url, error="h").save(buffer, kind="svg", scale=4, border=4, light="#ffffff")
    return "data:image/svg+xml;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def object_key(template: CertificateTemplate, cohort: Cohort, cert_id: str, ext: str) -> str:
    return f"{cohort.course.slug}/{cohort.year}/{cert_id}.{ext}"


def certificate_url(template: CertificateTemplate, cohort: Cohort, cert_id: str) -> str:
    return f"{template.url_base}/{object_key(template, cohort, cert_id, 'pdf')}"


def existing_certificate_key(template: CertificateTemplate, url: str | None) -> str:
    """Resolve the stored PDF to an object in this template's certificate bucket."""
    origin = f"{template.url_base}/"
    key = (url or "").removeprefix(origin)
    if (
        not url
        or not url.startswith(origin)
        or not re.fullmatch(r"[a-zA-Z0-9_-]+/[0-9]{4}/[a-zA-Z0-9_-]+\.pdf", key)
    ):
        raise CertificateError(
            "invalid_existing_certificate",
            "Each selected enrollment must have a certificate on the configured origin.",
        )
    return key


def graduates(cohort: Cohort) -> list[Graduate]:
    """Enrollments with at least ``min_projects_to_pass`` passed project submissions."""
    rows = (
        Enrollment.objects.filter(course=cohort)
        .select_related("student", "student__learner_profile")
        .annotate(
            passed_projects=Count(
                "projectsubmission",
                filter=Q(projectsubmission__passed=True, projectsubmission__project__course=cohort),
                distinct=True,
            )
        )
        .filter(passed_projects__gte=max(cohort.min_projects_to_pass, 1))
        .order_by("id")
    )
    result = []
    for enrollment in rows:
        result.append(
            Graduate(
                enrollment_id=enrollment.pk,
                name=recipient_name(enrollment),
                certificate_id=certificate_hash(enrollment.student.email),
                existing_url=enrollment.certificate_url,
            )
        )
    return result


def render(
    template: CertificateTemplate,
    fmt: str,
    spec: dict[str, Any],
    *,
    attempts: int = RENDER_ATTEMPTS,
) -> bytes:
    if not settings.BANNER_GENERATOR_URL:
        raise CertificateError(
            "renderer_not_configured", "BANNER_GENERATOR_URL is not configured.", 503
        )
    payload: dict[str, Any] = {
        "template": template.banner_template,
        "size": template.banner_size,
        "width": CERT_WIDTH,
        "height": CERT_HEIGHT,
        "format": fmt,
        "data": spec,
    }
    headers = {}
    if settings.BANNER_GENERATOR_TOKEN:
        headers["Authorization"] = f"Bearer {settings.BANNER_GENERATOR_TOKEN}"
    # The renderer is a Lambda URL that answers 502/503 under load or on a cold start (seen
    # 2026-12-23 while a manual run shared it), so a transient answer is retried a few times.
    for attempt in range(1, attempts + 1):
        try:
            response = requests.post(
                settings.BANNER_GENERATOR_URL,
                json=payload,
                headers=headers,
                timeout=settings.BANNER_GENERATOR_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            if attempt < attempts:
                time.sleep(RENDER_RETRY_SECONDS * attempt)
                continue
            raise CertificateError(
                "renderer_unreachable", f"Renderer call failed: {exc}", 502
            ) from exc
        if response.status_code in RENDER_TRANSIENT_STATUSES and attempt < attempts:
            time.sleep(RENDER_RETRY_SECONDS * attempt)
            continue
        break
    if response.status_code != 200 or not response.content:
        raise CertificateError(
            "renderer_error", f"Renderer returned HTTP {response.status_code}.", 502
        )
    return compact_render(template.banner_template, fmt, response.content)


def _spec(
    template,
    cohort,
    name: str,
    cert_id: str,
    *,
    url: str | None = None,
    printed_date: str | None = None,
) -> dict:
    if not name.strip():
        raise CertificateError("no_name_on_record", NO_NAME_REASON)
    url = url or certificate_url(template, cohort, cert_id)
    signer = get_signer(cohort)
    return {
        "name": name,
        "course_name": certificate_course_name(cohort),
        "dates": printed_date or certificate_date(cohort, template),
        "certificate_id": cert_id[:6],
        "certificate_url": url,
        "qr": qr_data_uri(certificate_page_url(url)),
        "instructor_name": signer.instructor_name,
        "instructor_title": signer.instructor_title,
        "signature": signer.signature_image,
    }


def preview_certificate(cohort: Cohort, name: str, fmt: str = "pdf") -> bytes:
    """Render one certificate for ``name``; publishes nothing and changes no rows."""
    name = name.strip()
    if not name:
        raise CertificateError("name_required", "Name is required.")
    if fmt not in ("pdf", "png"):
        raise CertificateError("bad_format", "Format must be pdf or png.")
    template = get_template(cohort)
    cert_id = "preview" + hashlib.sha1(name.encode()).hexdigest()[:34]  # noqa: S324
    spec = _spec(template, cohort, name, cert_id)
    # Like the legacy pipeline's Rick Astley row: the QR/link of a preview must not look issued.
    spec["certificate_url"] = PREVIEW_URL
    spec["qr"] = qr_data_uri(PREVIEW_URL)
    return render(template, fmt, spec)


def _aws_client(service: str):
    import boto3  # type: ignore[import-untyped]

    # Never fall back to the process's ambient AWS identity: on production that is
    # the read-only media user, so publishing dies with an opaque S3 AccessDenied
    # after the renderer has already been called for every graduate.
    if not (settings.CERTIFICATE_AWS_ACCESS_KEY_ID and settings.CERTIFICATE_AWS_SECRET_ACCESS_KEY):
        raise CertificateError(
            "certificate_aws_not_configured",
            "CERTIFICATE_AWS_ACCESS_KEY_ID and CERTIFICATE_AWS_SECRET_ACCESS_KEY are not "
            "configured; certificates need credentials that can write to the certificate bucket.",
            503,
        )
    return boto3.client(
        service,
        region_name=settings.CERTIFICATE_AWS_REGION,
        aws_access_key_id=settings.CERTIFICATE_AWS_ACCESS_KEY_ID,
        aws_secret_access_key=settings.CERTIFICATE_AWS_SECRET_ACCESS_KEY,
    )


def _s3_client(template: CertificateTemplate):
    return _aws_client("s3")


def _cloudfront_client(template: CertificateTemplate):
    return _aws_client("cloudfront")


def invalidate_cdn(template: CertificateTemplate, keys: list[str], *, client=None) -> bool:
    """Drop the CDN's copies of re-published objects so the old render stops being served.

    Returns whether an invalidation was requested.  The objects are already published when this
    runs, so a CDN failure is logged instead of failing the issue: ``CERT_CACHE_CONTROL`` still
    bounds how long an old copy can live.
    """
    if not template.cloudfront_distribution_id or not keys:
        return False
    try:
        cloudfront = client or _cloudfront_client(template)
        for start in range(0, len(keys), INVALIDATION_BATCH):
            paths = [f"/{key}" for key in keys[start : start + INVALIDATION_BATCH]]
            cloudfront.create_invalidation(
                DistributionId=template.cloudfront_distribution_id,
                InvalidationBatch={
                    "Paths": {"Quantity": len(paths), "Items": paths},
                    "CallerReference": f"certificates-{uuid.uuid4().hex}",
                },
            )
    except Exception:
        logger.exception(
            "CDN invalidation failed for distribution %s (%d objects)",
            template.cloudfront_distribution_id,
            len(keys),
        )
        return False
    return True


def issue_certificates(
    cohort: Cohort,
    *,
    enrollment_ids: list[int] | None = None,
    s3_client=None,
    cloudfront_client=None,
) -> list[dict]:
    """Render, publish and record certificates now, replacing any that exist.

    A deliberate staff issue.  The automatic path is ``courses.services.certificate_queue``.
    """
    people = [
        p for p in graduates(cohort) if enrollment_ids is None or p.enrollment_id in enrollment_ids
    ]
    return _issue_graduates(
        cohort,
        get_template(cohort),
        people,
        s3_client=s3_client,
        cloudfront_client=cloudfront_client,
    )


def _issue_graduates(
    cohort: Cohort,
    template: CertificateTemplate,
    people: list[Graduate],
    *,
    s3_client=None,
    cloudfront_client=None,
) -> list[dict]:
    s3 = s3_client
    issued = []
    published: list[str] = []
    for graduate in people:
        if not graduate.name:
            logger.warning(
                "Certificate skipped for enrollment %s: %s", graduate.enrollment_id, NO_NAME_REASON
            )
            continue
        if s3 is None:
            s3 = _s3_client(template)
        with transaction.atomic():
            rows = Enrollment.objects.filter(pk=graduate.enrollment_id)
            serialize_rows(rows)
            url = publish_certificate(cohort, template, graduate, s3, published)
            record_certificate(rows.get(), graduate, url)
        issued.append({"enrollment_id": graduate.enrollment_id, "name": graduate.name, "url": url})
    invalidate_cdn(template, published, client=cloudfront_client)
    return issued


def publish_certificate(
    cohort: Cohort,
    template: CertificateTemplate,
    graduate: Graduate,
    s3,
    published: list[str],
    *,
    attempts: int = RENDER_ATTEMPTS,
) -> str:
    """Render and upload one graduate's files; returns the URL and changes no row."""
    spec = _spec(template, cohort, graduate.name, graduate.certificate_id)
    for fmt, content_type in (("pdf", "application/pdf"), ("png", "image/png")):
        key = object_key(template, cohort, graduate.certificate_id, fmt)
        content = render(template, fmt, spec, attempts=attempts)
        _publish_certificate_object(s3, template, key, content_type, content)
        published.append(key)
    return spec["certificate_url"]


def record_certificate(enrollment: Enrollment, graduate: Graduate, url: str) -> None:
    """Store a published certificate's URL everywhere it is read from."""
    from courses.services.certificate_unification import ensure_cb_certificate_for_enrollment
    from courses.services.learner_state import bump_learner_state

    Enrollment.objects.filter(pk=enrollment.pk).update(certificate_url=url)
    enrollment.certificate_url = url
    ensure_cb_certificate_for_enrollment(enrollment, url=url, cert_hash=graduate.certificate_id)
    # The queryset ``update()`` sends no signal: the certificate URL
    # rides the learner's enrollment snapshot.
    bump_learner_state(user_ids=[enrollment.student_id])


def _publish_certificate_object(s3, template, key, content_type, body):
    s3.put_object(
        Bucket=template.s3_bucket,
        Key=key,
        Body=body,
        ContentType=content_type,
        CacheControl=CERT_CACHE_CONTROL,
    )


class ReissueAuditTarget(TypedDict):
    target_type: str
    target_label: str
    context: AuditWriteContext


def reissue_certificate(
    cohort: Cohort,
    template: CertificateTemplate,
    graduate: Graduate,
    *,
    printed_date: str,
    audit_context: AuditWriteContext,
) -> dict:
    """Replace the files at a graduate's already-issued URL and audit the publication."""
    metadata: dict[str, Any] = {"cohort_id": cohort.pk, "printed_date": printed_date}
    target: ReissueAuditTarget = {
        "target_type": "courses.enrollment",
        "target_label": str(graduate.enrollment_id),
        "context": audit_context,
    }
    attempt = record_audit_event(
        action="courses.certificate.reissue_started",
        outcome=AuditEvent.Outcome.SUCCEEDED,
        metadata=metadata,
        **target,
    )
    metadata["attempt_id"] = str(attempt.pk)
    attempted_keys: list[str] = []
    uploaded = 0
    try:
        with transaction.atomic():
            rows = Enrollment.objects.filter(pk=graduate.enrollment_id)
            serialize_rows(rows)
            current_url = rows.get().certificate_url
            if current_url != graduate.existing_url:
                raise CertificateError("certificate_changed", "Reload the plan and retry.", 409)
            pdf_key = existing_certificate_key(template, current_url)
            cert_id = pdf_key.rsplit("/", 1)[-1].removesuffix(".pdf")
            url = f"{template.url_base}/{pdf_key}"
            spec = _spec(
                template, cohort, graduate.name, cert_id, url=url, printed_date=printed_date
            )
            assets = [
                (fmt, content_type, render(template, fmt, spec))
                for fmt, content_type in (("pdf", "application/pdf"), ("png", "image/png"))
            ]
            s3 = _s3_client(template)
            for fmt, content_type, body in assets:
                key = f"{pdf_key.removesuffix('.pdf')}.{fmt}"
                attempted_keys.append(key)
                _publish_certificate_object(s3, template, key, content_type, body)
                uploaded += 1
            event = record_audit_event(
                action="courses.certificate.reissued",
                outcome=AuditEvent.Outcome.SUCCEEDED,
                changes={"published_objects": uploaded},
                metadata=metadata,
                **target,
            )
    except Exception:
        record_audit_event(
            action="courses.certificate.reissued",
            outcome=AuditEvent.Outcome.FAILED,
            changes={"published_objects": uploaded},
            metadata=metadata,
            **target,
        )
        raise
    finally:
        invalidate_cdn(template, attempted_keys)
    return {
        "enrollment_id": graduate.enrollment_id,
        "name": graduate.name,
        "url": url,
        "audit_event_id": str(event.pk),
    }


def write_urls_to_cmp(cohort: Cohort, issued: list[dict], *, session=None) -> int:
    """POST issued certificate URLs to CMP ``/api/courses/{slug}/certificates``."""
    if not settings.CMP_STAFF_API_TOKEN:
        raise CertificateError("cmp_not_configured", "CMP_STAFF_API_TOKEN is not configured.", 503)
    http = session or requests
    email_by_enrollment = dict(
        Enrollment.objects.filter(pk__in=[i["enrollment_id"] for i in issued]).values_list(
            "pk", "student__email"
        )
    )
    body = {
        "certificates": [
            {"email": email_by_enrollment[i["enrollment_id"]], "certificate_path": i["url"]}
            for i in issued
        ]
    }
    response = http.post(
        f"{settings.CMP_BASE_URL}/api/courses/{cohort.slug}/certificates",
        json=body,
        headers={"Authorization": f"Bearer {settings.CMP_STAFF_API_TOKEN}"},
        timeout=60,
    )
    if response.status_code >= 300:
        raise CertificateError("cmp_error", f"CMP returned HTTP {response.status_code}.", 502)
    return len(issued)


# -- capability services (Studio button, admin API / dtc CLI) ---------------------------


def _cohort(slug: str) -> Cohort:
    cohort = Cohort.objects.select_related("course").filter(slug=slug).first()
    if cohort is None:
        raise CertificateError("unknown_cohort", "Cohort was not found.", 404)
    return cohort


def preview_service(payload: dict, *, cohort_slug: str, context=None) -> dict:
    del context
    cohort = _cohort(cohort_slug)
    name = str(payload.get("name") or "")
    fmt = str(payload.get("format") or "pdf")
    content = preview_certificate(cohort, name, fmt)
    return {
        "cohort": cohort.slug,
        "name": name.strip(),
        "format": fmt,
        "date": certificate_date(cohort, get_template(cohort)),
        "content_type": "application/pdf" if fmt == "pdf" else "image/png",
        "filename": f"preview-{cohort.slug}.{fmt}",
        "content_base64": base64.b64encode(content).decode("ascii"),
    }


def issue_service(
    payload: dict, *, cohort_slug: str, context: ServiceContext | None = None
) -> dict:
    """Without ``confirm`` equal to the cohort slug this only reports the plan.

    A confirmed issue for the cohort queues every graduate without a certificate for the
    background worker, which also emails them.  Naming ``enrollment_ids`` renders those few
    inside the request, replaces their files and emails nobody.
    """
    from courses.services.certificate_queue import queue_cohort

    cohort = _cohort(cohort_slug)
    template = get_template(cohort)
    people = graduates(cohort)
    ids = payload.get("enrollment_ids")
    if ids is not None:
        if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
            raise CertificateError("bad_enrollment_ids", "enrollment_ids must be a list of ints.")
        people = [p for p in people if p.enrollment_id in ids]
    named = [p for p in people if p.name]
    skipped = [
        {"enrollment_id": p.enrollment_id, "reason": NO_NAME_REASON}
        for p in people
        if not p.name and (ids is not None or not p.existing_url)
    ]
    reissue_date = None
    if "reissue_date" in payload:
        if not ids or set(ids) != {p.enrollment_id for p in people}:
            raise CertificateError(
                "bad_enrollment_ids", "Reissue requires explicit IDs of eligible graduates."
            )
        try:
            day = date.fromisoformat(payload["reissue_date"])
        except (TypeError, ValueError):
            raise CertificateError(
                "bad_reissue_date", "Use YYYY-MM-DD for the reissue date."
            ) from None
        reissue_date = f"{day.day} {day:%B %Y}"
    urls = {
        p.enrollment_id: (
            f"{template.url_base}/{existing_certificate_key(template, p.existing_url)}"
            if reissue_date is not None
            else certificate_url(template, cohort, p.certificate_id)
        )
        for p in named
    }
    result = {
        "cohort": cohort.slug,
        "date": reissue_date or certificate_date(cohort, template),
        "graduate_count": len(people),
        "missing_count": sum(not p.existing_url for p in people),
        "graduates": [
            {
                "enrollment_id": p.enrollment_id,
                "name": p.name,
                "url": urls[p.enrollment_id],
            }
            for p in named
        ],
        "executed": False,
        "issued": [],
        "queued": 0,
        "skipped": skipped,
    }
    if payload.get("confirm") != cohort.slug:
        return result
    if ids is None:
        return {**result, "executed": True, "queued": queue_cohort(cohort)}
    if len(named) > MAX_IN_REQUEST:
        raise CertificateError(
            "too_many_for_request", f"Name at most {MAX_IN_REQUEST} enrollments per request."
        )
    audit_context = AuditWriteContext.for_actor_ref(context) if context else AuditWriteContext()
    for item in skipped:
        record_audit_event(
            action="courses.certificate.issue_skipped",
            outcome=AuditEvent.Outcome.DENIED,
            target_type="courses.enrollment",
            target_label=str(item["enrollment_id"]),
            metadata={"cohort_id": cohort.pk, "reason": NO_NAME_REASON},
            context=audit_context,
        )
    if reissue_date is None:
        issued = _issue_graduates(cohort, template, named)
    else:
        issued = [
            reissue_certificate(
                cohort, template, p, printed_date=reissue_date, audit_context=audit_context
            )
            for p in named
        ]
    return {**result, "executed": True, "issued": issued}


def list_service(payload: dict, *, context=None) -> dict:
    """Cohorts whose course has a certificate template: date, signer, graduates, queue state."""
    from courses.services.certificate_queue import queue_counts

    del payload, context
    cohorts = (
        Cohort.objects.select_related("course")
        .filter(course__certificate_template__isnull=False)
        .order_by("-year", "slug")
    )
    signers = dict(CertificateSigner.objects.values_list("cohort_id", "instructor_name"))
    queue = queue_counts()
    items = []
    for cohort in cohorts:
        template = cohort.course.certificate_template
        people = graduates(cohort)
        try:
            date = certificate_date(cohort, template)
        except CertificateError:
            date = None
        items.append(
            {
                "cohort": cohort.slug,
                "title": cohort.title,
                "banner_template": template.banner_template,
                "date": date,
                "signer": signers.get(cohort.pk),
                "graduate_count": len(people),
                "missing_count": sum(not p.existing_url for p in people),
                "queue": queue.get(cohort.pk, {}),
            }
        )
    return {"items": items}
