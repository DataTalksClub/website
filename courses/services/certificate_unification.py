"""Unification of DTC course certificates onto ``community_base.curriculum.Certificate``.

Bridges ``courses.Course`` / ``courses.Cohort`` / ``courses.Enrollment`` onto
``cb_curriculum.Course`` / ``cb_curriculum.Cohort`` / ``cb_curriculum.Enrollment`` /
``cb_curriculum.Certificate`` so that ``cb_curriculum.Certificate`` is the serving
record for DTC certificates and powers self-service profile name correction and
reissue via ``community_base.coursework.certificate_reissue``.
"""

from __future__ import annotations

from community_base.coursework.certificate_reissue import (
    invalidate_cloudfront_paths,
)
from community_base.coursework.certificates import issue_certificate as cb_issue_certificate
from community_base.curriculum.models import Certificate as CBCertificate
from community_base.curriculum.models import Cohort as CBCohort
from community_base.curriculum.models import Course as CBCourse
from community_base.curriculum.models import Enrollment as CBEnrollment
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from courses.models.cohort import Enrollment
from courses.models.learner_profile import ensure_learner_profile, learner_profile_for


def ensure_cb_course(site_course) -> CBCourse:
    """Return or create the ``cb_curriculum.Course`` mirror for ``courses.Course``."""
    cb_course, _ = CBCourse.objects.get_or_create(
        slug=site_course.slug,
        defaults={
            "title": site_course.title[:200],
            "description": getattr(site_course, "description", "") or "",
            "visible": bool(getattr(site_course, "visible", True)),
        },
    )
    return cb_course


def ensure_cb_cohort(site_cohort) -> CBCohort:
    """Return or create the ``cb_curriculum.Cohort`` mirror for ``courses.Cohort``."""
    cb_course = ensure_cb_course(site_cohort.course)
    cohort_slug = (site_cohort.identifier or site_cohort.slug or f"cohort-{site_cohort.pk}")[:300]
    cb_cohort, _ = CBCohort.objects.get_or_create(
        course=cb_course,
        slug=cohort_slug,
        defaults={
            "title": site_cohort.title[:200],
            "mode": (
                "self_paced"
                if getattr(site_cohort, "delivery_mode", "live") == "self_paced"
                else "cohort"
            ),
            "start_date": getattr(site_cohort, "start_date", None),
            "end_date": getattr(site_cohort, "end_date", None),
            "min_projects_to_pass": max(
                int(getattr(site_cohort, "min_projects_to_pass", 1) or 1), 0
            ),
            "visible": bool(getattr(site_cohort, "visible", True)),
            "finished": bool(getattr(site_cohort, "finished", False)),
        },
    )
    return cb_cohort


def ensure_cb_enrollment(site_enrollment: Enrollment) -> CBEnrollment:
    """Return or create the ``cb_curriculum.Enrollment`` mirror for ``courses.Enrollment``."""
    cb_cohort = ensure_cb_cohort(site_enrollment.course)
    cb_enrollment, _ = CBEnrollment.objects.get_or_create(
        user=site_enrollment.student,
        cohort=cb_cohort,
        defaults={
            "display_name": (site_enrollment.display_name or "")[:200],
            "display_on_leaderboard": bool(site_enrollment.display_on_leaderboard),
            "display_public_profile": bool(site_enrollment.display_public_profile),
            "certificate_url": (site_enrollment.certificate_url or "")[:500],
        },
    )
    return cb_enrollment


@transaction.atomic
def ensure_cb_certificate_for_enrollment(
    site_enrollment: Enrollment,
    *,
    url: str | None = None,
    cert_hash: str = "",
) -> CBCertificate | None:
    """Ensure ``cb_curriculum.Certificate`` exists and matches ``site_enrollment``."""
    target_url = (url if url is not None else site_enrollment.certificate_url or "").strip()
    if not target_url:
        return None
    cb_enrollment = ensure_cb_enrollment(site_enrollment)
    cb_cert, _ = cb_issue_certificate(cb_enrollment, url=target_url)
    if cert_hash and cb_cert.hash != cert_hash:
        cb_cert.hash = cert_hash[:64]
        cb_cert.save(update_fields=["hash"])
    return cb_cert


def backfill_cb_certificates() -> int:
    """Backfill existing ``courses.Enrollment`` certificates into ``cb_curriculum.Certificate``."""
    existing = set(CBCertificate.objects.exclude(url="").values_list("enrollment__user_id", "url"))
    count = 0
    qs = (
        Enrollment.objects.filter(certificate_url__isnull=False)
        .exclude(certificate_url="")
        .select_related("student", "course__course")
        .order_by("id")
    )
    for enrollment in qs:
        if (enrollment.student_id, (enrollment.certificate_url or "").strip()) in existing:
            continue
        cert = ensure_cb_certificate_for_enrollment(enrollment)
        if cert is not None:
            count += 1
    return count


class DTCertificateReissueBackend:
    """Community Base reissue backend for DataTalks.Club."""

    def get_profile_name(self, user) -> str:
        profile = learner_profile_for(user)
        if profile is not None:
            cert_name = (profile.certificate_name or "").strip()
            if cert_name:
                return cert_name
        full_name = (user.get_full_name() or "").strip()
        if full_name:
            return full_name
        return (user.email or "").strip()

    def set_profile_name(self, user, new_name: str) -> None:
        cleaned = new_name.strip()
        profile = ensure_learner_profile(user)
        profile.certificate_name = cleaned
        profile.profile_confirmed_at = timezone.now()
        profile.save(update_fields=["certificate_name", "profile_confirmed_at"])
        CBEnrollment.objects.filter(user=user, display_public_profile=True).update(
            display_name=cleaned[:200]
        )
        from courses.services.learner_state import bump_learner_state
        from courses.views.course_leaderboard_data import invalidate_leaderboard_cache

        bump_learner_state(user_ids=[user.pk])
        for cohort_id in Enrollment.objects.filter(student=user).values_list(
            "course_id", flat=True
        ):
            invalidate_leaderboard_cache(cohort_id)

    def list_user_certificates(self, user) -> list[CBCertificate]:
        return list(
            CBCertificate.objects.filter(enrollment__user=user)
            .exclude(url="")
            .select_related("enrollment__cohort__course", "enrollment__user")
            .order_by("issued_at", "pk")
        )

    def reissue_certificate(
        self,
        certificate: CBCertificate,
        *,
        new_name: str,
        s3_client=None,
        cloudfront_client=None,
    ) -> str:
        from courses.certificate_pages import certificate_address
        from courses.services.certificates import (
            CERT_CACHE_CONTROL,
            _s3_client,
            _spec,
            certificate_hash,
            get_template,
            object_key,
            render,
        )

        enrollment = (
            Enrollment.objects.filter(
                student_id=certificate.enrollment.user_id,
                certificate_url=certificate.url,
            )
            .select_related("course__course", "student")
            .first()
        )
        if enrollment is None:
            raise RuntimeError(
                f"No DTC enrollment matches certificate {certificate.pk} ({certificate.url})."
            )

        cohort = enrollment.course
        template = get_template(cohort)
        address = certificate_address(certificate.url)
        cert_id = (
            address.cert_id
            if address is not None
            else (certificate.hash or certificate_hash(enrollment.student.email))
        )
        spec = _spec(
            template, cohort, new_name.strip(), cert_id, url=certificate.url if address else None
        )
        # Preserve the exact existing URL
        spec["certificate_url"] = certificate.url

        s3 = s3_client or _s3_client(template)
        published_keys: list[str] = []
        for fmt, content_type in (("pdf", "application/pdf"), ("png", "image/png")):
            key = object_key(template, cohort, cert_id, fmt)
            s3.put_object(
                Bucket=template.s3_bucket,
                Key=key,
                Body=render(template, fmt, spec),
                ContentType=content_type,
                CacheControl=CERT_CACHE_CONTROL,
            )
            published_keys.append(key)

        dist_id = (template.cloudfront_distribution_id or "").strip()
        if dist_id and published_keys:
            ok = invalidate_cloudfront_paths(
                dist_id,
                published_keys,
                client=cloudfront_client,
                aws_access_key_id=getattr(settings, "CERTIFICATE_AWS_ACCESS_KEY_ID", ""),
                aws_secret_access_key=getattr(settings, "CERTIFICATE_AWS_SECRET_ACCESS_KEY", ""),
                aws_region=getattr(settings, "CERTIFICATE_AWS_REGION", ""),
            )
            if not ok:
                raise RuntimeError(f"CloudFront invalidation failed for distribution {dist_id}.")
        return certificate.url
