"""Per-request memoized viewer registration and enrollment snapshots.

A logged-in request to a course page checks registration walls, running
enrollments, family offer status, registration panel state, and cross-sell
suggestions — each of which used to query ``CourseRegistration`` and
``Enrollment`` independently for the same viewer.  Loading each table once
per request (keyed through ``core.request_cache``) collapses those 7–8
round trips into 2 queries while preserving live reads outside a request.
"""

from __future__ import annotations

from django.db.models import Q

from core.request_cache import current_memo, memoized
from course_management.mail_payloads import normalized_user_email
from courses.models.cohort import CourseRegistration, Enrollment


def viewer_enrollments(user) -> list[Enrollment]:
    """Return every ``Enrollment`` belonging to ``user`` (newest cohort first)."""

    if not getattr(user, "is_authenticated", False):
        return []

    def _load() -> list[Enrollment]:
        return list(
            Enrollment.objects.filter(student=user)
            .select_related("course", "course__course")
            .order_by("-course__year", "-course__id")
        )

    if current_memo() is None:
        return _load()
    return memoized(f"courses.viewer_enrollments:{user.pk}", _load)


def viewer_registrations(user) -> list[CourseRegistration]:
    """Return every ``CourseRegistration`` owned by ``user`` or their normalized email."""

    if not getattr(user, "is_authenticated", False):
        return []

    email = normalized_user_email(user)

    def _load() -> list[CourseRegistration]:
        owner = Q(user=user) | Q(email_normalized=email) if email else Q(user=user)
        rows = list(
            CourseRegistration.objects.filter(owner)
            # ``course__course`` rides along: family-landing and invite flows
            # read ``registration.course.course`` (the family) for every row,
            # and a lazy load there costs a round trip per render.
            .select_related("campaign", "course", "course__course")
            .order_by("-updated_at", "-pk")
        )
        for row in rows:
            if row.user_id == user.pk:
                # Attach the already-loaded request user so callers reading
                # ``registration.user`` (e.g. cross-sell) never fire a lazy
                # ``SELECT accounts_user``.
                row.user = user
        return rows

    if current_memo() is None:
        return _load()
    return memoized(f"courses.viewer_registrations:{user.pk}:{email}", _load)
