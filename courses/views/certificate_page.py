"""The public page of a DTC course certificate: what every share link opens."""

from __future__ import annotations

from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache

from courses import certificate_pages
from courses.course_page_content import (
    FamilySyllabusRow,
    authored_syllabus_rows,
    family_syllabus_rows,
)
from courses.models.cohort import Cohort, CurriculumFormat
from courses.models.curriculum import Module
from courses.models.shared_curriculum import SharedModule
from courses.views.course_homeworks import homework_rows_for_cohort


def _cohort_syllabus(cohort: Cohort) -> tuple[FamilySyllabusRow, ...]:
    if cohort.course.syllabus:
        return authored_syllabus_rows(cohort.course.syllabus)
    if cohort.curriculum_format == CurriculumFormat.SHARED:
        return family_syllabus_rows(
            list(
                SharedModule.objects.filter(
                    curriculum__course_id=cohort.course_id,
                    placements__cohort=cohort,
                    published=True,
                    retired_at__isnull=True,
                )
                .only("slug", "title", "summary")
                .order_by("placements__position")
            )
        )
    if cohort.curriculum_format == CurriculumFormat.MODULES:
        return family_syllabus_rows(
            list(
                Module.objects.filter(cohort=cohort, flow_items__cohort=cohort).order_by(
                    "flow_items__position"
                )
            )
        )
    # Courses without imported modules use their homework rows as syllabus
    # units on the family page. Use the certificate's cohort for those rows.
    return family_syllabus_rows(
        [
            homework
            for homework in homework_rows_for_cohort(cohort)
            if "[draft]" not in homework.title.lower()
        ]
    )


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
            "syllabus": _cohort_syllabus(cohort),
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
