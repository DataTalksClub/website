"""Service helpers for managing per-course Studio operator scopes."""

from __future__ import annotations

from typing import Any

from django.db import transaction

from courses.models import Course, CourseOperatorScope


@transaction.atomic
def grant_course_operator_scope(
    user: Any,
    course: Course,
    *,
    granted_by: Any | None = None,
    ensure_staff: bool = True,
) -> tuple[CourseOperatorScope, bool]:
    """Grant a user Studio course-operator authority on one course family.

    Studio access requires ``is_staff=True`` so login issues a revocable
    ``StaffSession`` and Studio gates recognize the account as staff.
    ``is_staff`` alone grants no Django admin or Studio permissions because
    Studio authorization is deny-by-default.
    """

    scope, created = CourseOperatorScope.objects.get_or_create(
        user=user,
        course=course,
        defaults={"granted_by": granted_by},
    )
    if ensure_staff and not getattr(user, "is_staff", False):
        user.is_staff = True
        user.save(update_fields=["is_staff"])
    return scope, created


@transaction.atomic
def revoke_course_operator_scope(user: Any, course: Course) -> bool:
    """Remove a user's operator scope on one course family."""

    deleted, _ = CourseOperatorScope.objects.filter(user=user, course=course).delete()
    return deleted > 0


def list_course_operator_scopes(
    *,
    user: Any | None = None,
    course: Course | None = None,
):
    """Return CourseOperatorScope rows ordered by course slug and user id."""

    queryset = CourseOperatorScope.objects.select_related("user", "course", "granted_by")
    if user is not None:
        queryset = queryset.filter(user=user)
    if course is not None:
        queryset = queryset.filter(course=course)
    return queryset.order_by("course__slug", "user_id")
