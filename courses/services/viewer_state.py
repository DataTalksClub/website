"""Per-request memoized viewer registration and enrollment snapshots.

A logged-in request to a course page checks registration walls, running
enrollments, family offer status, registration panel state, and cross-sell
suggestions — each of which used to query ``CourseRegistration`` and
``Enrollment`` independently for the same viewer.  Loading each table once
per request (keyed through ``core.request_cache``) collapses those 7–8
round trips into 2 queries while preserving live reads outside a request.

Budget: :func:`viewer_snapshot` costs exactly 2 SQL statements on the first
call of a request (one per table, both indexed point lookups) and 0 after
that; anonymous viewers cost 0.  Keep it that way: every reader must go
through these helpers instead of querying the tables directly.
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


def viewer_snapshot(user) -> tuple[list[Enrollment], list[CourseRegistration]]:
    """Both viewer snapshots, each loaded at most once per request.

    The one entry point for views that need the viewer's own rows: the
    enrollments first, then the registrations.  The two loaders stay
    memoized under their own keys (other readers call them directly), so
    this costs exactly 2 SQL statements on a request's first call and 0
    after that — never one per reader.
    """

    return (viewer_enrollments(user), viewer_registrations(user))
