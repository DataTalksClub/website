"""Delivery-context resolution for shared course pages.

A shared module or lesson page is one canonical page for every delivery.  A
cohort lives only in the URL path (``/courses/<family>/<cohort>/...``), never
in a query: the cohort-free module and lesson paths always mean the current
edition, and a ``?cohort=`` value is simply ignored.  The context service
decides which cohort's delivery panel and rail the reader sees, with this
precedence:

1. the reader's sole enrollment, when there is exactly one;
2. the session cohort, set by the reader's last ``/courses/<family>/<cohort>/...``
   visit or the rail's "Viewing as" switch, when it still resolves to a
   visible cohort of the same course;
3. the newest visible cohort among a multi-enrolled reader's own deliveries;
4. otherwise no cohort (the rail then shows the newest cohort's homework).

Context changes only the delivery panel and links.  It never changes the
shared lesson body or the canonical path, and any session/authenticated
variant marks the response private so it can never be shared-cached.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from django.http import HttpRequest

from core.shared_public_cache import shared_public_value
from courses.models import Cohort, Course, Enrollment

COHORT_SESSION_KEY_PREFIX = "course-context:"
MAX_IDENTIFIER_CHARS = 80
_IDENTIFIER = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

ContextSource = Literal["remembered", "sole_enrollment", "newest_enrollment", "none"]


@dataclass(frozen=True, slots=True)
class DeliveryContext:
    """The resolved delivery context for one request on one course."""

    course: Course
    cohort: Cohort | None
    enrollment: Enrollment | None
    source: ContextSource
    has_multiple_enrollments: bool
    authenticated: bool = False

    @property
    def varies_response(self) -> bool:
        """Whether this context makes the response private/uncacheable.

        A context-free anonymous lesson stays public-cache eligible; a
        remembered session preference or authenticated enrollment state
        must never be shared.
        """

        return self.source != "none" or self.authenticated


def _session_key(course_slug: str) -> str:
    return f"{COHORT_SESSION_KEY_PREFIX}{course_slug}"


def remembered_cohort_identifier(request: HttpRequest, course: Course) -> str | None:
    """Return the session-remembered cohort identifier for one course."""

    if not hasattr(request, "session"):
        return None
    value = request.session.get(_session_key(course.slug))
    if isinstance(value, str) and _IDENTIFIER.fullmatch(value) and len(value) <= MAX_IDENTIFIER_CHARS:
        return value
    return None


def remember_cohort_identifier(request: HttpRequest, course_slug: str, identifier: str) -> None:
    """Record the reader's cohort for one course in the session.

    Session state is keyed by course slug only -- never by email or any
    personal identifier.  Assigning marks the session modified even for the
    same value, and a modified session is an UPDATE on the primary at the end
    of the request: write only when the remembered cohort actually changes.
    """

    session = getattr(request, "session", None)
    if session is None:
        return
    if not _IDENTIFIER.fullmatch(identifier) or len(identifier) > MAX_IDENTIFIER_CHARS:
        return
    key = _session_key(course_slug)
    if session.get(key) != identifier:
        session[key] = identifier


def resolve_delivery_context(request: HttpRequest, course: Course) -> DeliveryContext:
    """Resolve the delivery context for a shared course page request."""

    authenticated = bool(getattr(request.user, "is_authenticated", False))
    enrolled_cohorts: list[Cohort] = []
    enrollment_by_cohort: dict[int, Enrollment] = {}
    if authenticated:
        for enrollment in Enrollment.objects.filter(
            student=request.user, course__course=course
        ).select_related("course"):
            enrolled_cohorts.append(enrollment.course)
            enrollment_by_cohort[enrollment.course_id] = enrollment
    has_multiple_enrollments = len(enrolled_cohorts) > 1

    def resolved(cohort: Cohort | None, source: ContextSource) -> DeliveryContext:
        return DeliveryContext(
            course=course,
            cohort=cohort,
            enrollment=enrollment_by_cohort.get(cohort.pk) if cohort is not None else None,
            source=source,
            has_multiple_enrollments=has_multiple_enrollments,
            authenticated=authenticated,
        )

    if len(enrolled_cohorts) == 1:
        return resolved(enrolled_cohorts[0], "sole_enrollment")
    remembered = remembered_cohort_identifier(request, course)
    if remembered is not None:
        cohort = _visible_course_cohort(course, remembered)
        if cohort is not None:
            return resolved(cohort, "remembered")
    visible_enrolled = [cohort for cohort in enrolled_cohorts if cohort.visible]
    if visible_enrolled:
        newest = max(visible_enrolled, key=lambda cohort: (cohort.year, cohort.identifier))
        return resolved(newest, "newest_enrollment")
    return resolved(None, "none")


def _visible_course_cohort(course: Course, identifier: str) -> Cohort | None:
    """One visible cohort of ``course`` by identifier, read from the shared public cache."""

    course_id = course.pk

    def build() -> Cohort | None:
        return (
            Cohort.objects.filter(course_id=course_id, identifier=identifier, visible=True)
            .select_related("course")
            .first()
        )

    return shared_public_value("course-cohort", build, parts=(course_id, identifier, True))


__all__ = (
    "COHORT_SESSION_KEY_PREFIX",
    "DeliveryContext",
    "remember_cohort_identifier",
    "remembered_cohort_identifier",
    "resolve_delivery_context",
)
