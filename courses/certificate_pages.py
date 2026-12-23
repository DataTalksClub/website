"""Public certificate pages and share links for every DTC course certificate.

Every course certificate DTC issues (the Studio pipeline in ``courses/services/certificates.py``
and the legacy zoomcamp-scoring pipeline before it) is a file at
``<url_base>/<course slug>/<year>/<certificate id>.pdf`` with a PNG render beside it, drawn from
the course's own ``CertificateTemplate``. The learner's ``Enrollment.certificate_url`` points at
that PDF. This module gives each such certificate a public page on the site,
``/certificates/<course slug>/<year>/<certificate id>/``, whose address mirrors the file's, so
no new identifier or column is needed and every certificate already issued has a page.

The share links and snippets come from the shared package builder
(``community_base.coursework.certificate_share``), the same one AI Shipping Labs uses.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

import requests
from community_base.coursework.certificate_share import CertificateShare, certificate_share
from django.core.cache import cache
from django.urls import reverse

from core.mail_context import site_url

ORGANIZATION_NAME = "DataTalks.Club"
MENTION = "@DataTalksClub"


@dataclass(frozen=True)
class CertificateAddress:
    course_slug: str
    year: int
    cert_id: str


def certificate_address(certificate_url: str) -> CertificateAddress | None:
    """The page address encoded in a certificate file URL, or ``None`` for another shape."""

    path = urlsplit((certificate_url or "").strip()).path
    parts = [part for part in path.split("/") if part]
    if len(parts) < 3 or not parts[-1].endswith(".pdf"):
        return None
    course_slug, year, filename = parts[-3:]
    cert_id = filename.removesuffix(".pdf")
    if not year.isdigit() or not cert_id or "." in cert_id:
        return None
    return CertificateAddress(course_slug, int(year), cert_id)


def certificate_page_path(certificate_url: str) -> str:
    """The site path of the certificate's public page ("" when the URL has another shape)."""

    address = certificate_address(certificate_url)
    if address is None:
        return ""
    return reverse(
        "course_certificate_page",
        args=[address.course_slug, address.year, address.cert_id],
    )


def certificate_page_url(certificate_url: str) -> str:
    path = certificate_page_path(certificate_url)
    return f"{site_url()}{path}" if path else ""


def certificate_image_url(certificate_url: str) -> str:
    """The PNG the Studio pipeline publishes beside a certificate PDF (unchecked)."""

    url = (certificate_url or "").strip()
    return f"{url.removesuffix('.pdf')}.png" if url.endswith(".pdf") else ""


IMAGE_CHECK_SECONDS = 24 * 3600


def published_image_url(certificate_url: str) -> str:
    """The certificate's PNG when it exists, else "".

    Certificates from the legacy pipeline have only the PDF; their page, embed and README
    snippets then fall back to text instead of pointing at a missing picture. One cached HEAD
    request per certificate per day.
    """

    url = certificate_image_url(certificate_url)
    if not url:
        return ""
    key = f"courses:certificate-image:{url}"
    cached = cache.get(key)
    if cached is None:
        try:
            response = requests.head(url, timeout=3, allow_redirects=True)
            cached = response.status_code == 200
        except requests.RequestException:
            return ""
        cache.set(key, cached, IMAGE_CHECK_SECONDS)
    return url if cached else ""


def cb_certificate_for_address(course_slug: str, year: int, cert_id: str):
    """Return the unified ``cb_curriculum.Certificate`` serving this address, if any."""
    from community_base.curriculum.models import Certificate as CBCertificate

    return (
        CBCertificate.objects.filter(url__endswith=f"/{course_slug}/{year}/{cert_id}.pdf")
        .select_related("enrollment__user", "enrollment__cohort__course")
        .order_by("issued_at", "pk")
        .first()
    )


def enrollment_for_address(course_slug: str, year: int, cert_id: str):
    from courses.models import Enrollment

    cb_cert = cb_certificate_for_address(course_slug, year, cert_id)
    if cb_cert is not None:
        enrollment = (
            Enrollment.objects.filter(
                student_id=cb_cert.enrollment.user_id,
                certificate_url=cb_cert.url,
            )
            .select_related("course__course", "student", "student__learner_profile")
            .order_by("id")
            .first()
        )
        if enrollment is not None:
            return enrollment

    return (
        Enrollment.objects.filter(certificate_url__endswith=f"/{course_slug}/{year}/{cert_id}.pdf")
        .select_related("course__course", "student", "student__learner_profile")
        .order_by("id")
        .first()
    )


def recipient_name(enrollment) -> str:
    from courses.models.learner_profile import learner_profile_for

    profile = learner_profile_for(enrollment.student)
    profile_name = (getattr(profile, "certificate_name", "") or "").strip()
    return (
        profile_name
        or enrollment.student.get_full_name().strip()
        or (enrollment.certificate_name or "").strip()
        or (enrollment.display_name or "").strip()
    )


def share_for(enrollment, address: CertificateAddress) -> CertificateShare:
    return certificate_share(
        page_url=certificate_page_url(enrollment.certificate_url),
        course_title=enrollment.course.title,
        organization_name=ORGANIZATION_NAME,
        certificate_id=address.cert_id,
        image_url=published_image_url(enrollment.certificate_url),
        mention=MENTION,
    )
