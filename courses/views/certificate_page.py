"""The public page of a DTC course certificate: what every share link opens."""

from __future__ import annotations

from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache

from courses import certificate_pages


@never_cache
def certificate_page(request, course_slug: str, year: int, cert_id: str):
    cb_certificate = certificate_pages.cb_certificate_for_address(course_slug, year, cert_id)
    enrollment = certificate_pages.enrollment_for_address(course_slug, year, cert_id)
    if enrollment is None:
        raise Http404
    address = certificate_pages.CertificateAddress(course_slug, year, cert_id)
    share = certificate_pages.share_for(enrollment, address)
    cohort = enrollment.course
    name = certificate_pages.recipient_name(enrollment)
    is_owner = request.user.is_authenticated and request.user.pk == enrollment.student_id
    title = f"{name} completed {cohort.title}" if name else f"{cohort.title} certificate"
    return render(
        request,
        "courses/certificate_page.html",
        {
            "cb_certificate": cb_certificate,
            "enrollment": enrollment,
            "cohort": cohort,
            "recipient_name": name,
            "share": share,
            "is_owner": is_owner,
            "name_correction_url": reverse("coursework_name_correction") if is_owner else "",
            "certificate_pdf_url": (
                cb_certificate.url.strip()
                if cb_certificate is not None and cb_certificate.url
                else enrollment.certificate_url.strip()
            ),
            "certificate_id": cert_id,
            "course_url": reverse("course_family", kwargs={"course_slug": cohort.course.slug}),
            "page_title": title,
            "seo_title": f"{title} · DataTalks.Club",
            "seo_description": (
                f"{cohort.title}: a free course by DataTalks.Club. "
                "This certificate confirms the course was completed."
            ),
            "canonical_url": share.page_url,
            "og_image_url": share.image_url,
        },
    )
