"""Delivery-context resolution for shared course pages.

A shared module or lesson page is one canonical page for every delivery.  The
context service decides -- never infers -- which cohort's delivery panel the
reader sees, with this precedence:

1. an explicit ``?cohort=<identifier>`` query value (duplicates, empty,
   malformed, or unknown values never fall back);
2. a remembered course preference in the session, when it still resolves to a
   visible cohort of the same course;
3. the reader's sole enrollment, when there is exactly one;
4. chooser state for zero or multiple eligible choices -- never an implicit
   newest-cohort selection.

A path-only family (the cohort-param pilot,
:mod:`courses.services.cohort_url_policy`) never carries ``?cohort=``: its
module and lesson views redirect such a request to the clean path after
remembering the value, and its precedence is the reader's sole enrollment, the
session cohort (set from any ``/courses/<family>/<cohort>/...`` visit), then
the newest visible cohort among a multi-enrolled reader's own deliveries; a
reader with none of those keeps the chooser state (the rail then shows the
newest cohort's homework).

Context changes only the delivery panel and links.  It never changes the
shared lesson body or the canonical path, and any query/session/authenticated
variant marks the response private so it can never be shared-cached.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from django.http import HttpRequest

from core.shared_public_cache import shared_public_value
from courses.models import Cohort, Course, Enrollment
from courses.services.cohort_url_policy import cohort_path_only

COHORT_QUERY_KEY = "cohort"
COHORT_SESSION_KEY_PREFIX = "course-context:"
MAX_QUERY_VALUE_CHARS = 80
_IDENTIFIER = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

ContextSource = Literal[
    "explicit", "remembered", "sole_enrollment", "newest_enrollment", "chooser", "invalid"
]


@dataclass(frozen=True, slots=True)
class DeliveryContext:
    """The resolved delivery context for one request on one course."""

    course: Course
    cohort: Cohort | None
    enrollment: Enrollment | None
    source: ContextSource
    explicit: bool
    has_multiple_enrollments: bool
    invalid_identifier: str | None
    authenticated: bool = False

    @property
    def needs_chooser(self) -> bool:
        return self.source == "chooser"

    @property
    def varies_response(self) -> bool:
        """Whether this context makes the response private/uncacheable.

        A clean, context-free anonymous lesson stays public-cache eligible;
        anything that varies the representation -- an explicit query, a
        remembered session preference, or authenticated enrollment state --
        must never be shared.
        """

        if self.invalid_identifier is not None:
            return True
        if self.source in {"explicit", "remembered", "sole_enrollment", "newest_enrollment"}:
            return True
        return self.authenticated


def remembered_cohort_identifier(request: HttpRequest, course: Course) -> str | None:
    """Return the session-remembered cohort identifier for one course."""

    if not hasattr(request, "session"):
        return None
    value = request.session.get(f"{COHORT_SESSION_KEY_PREFIX}{course.slug}")
    if (
        isinstance(value, str)
        and _IDENTIFIER.fullmatch(value)
        and len(value) <= MAX_QUERY_VALUE_CHARS
    ):
        return value
    return None


def remember_cohort(request: HttpRequest, course: Course, cohort: Cohort) -> None:
    """Record the reader's delivery preference for one course.

    Session state is keyed by course slug only -- never by email or any
    personal identifier.
    """

    if not hasattr(request, "session"):
        return
    key = f"{COHORT_SESSION_KEY_PREFIX}{course.slug}"
    # Assigning marks the session modified even for the same value, and a
    # modified session is an UPDATE on the primary at the end of the request:
    # write only when the remembered cohort actually changes.
    if request.session.get(key) == cohort.identifier:
        return
    request.session[key] = cohort.identifier


def remember_cohort_identifier(request: HttpRequest, course_slug: str, identifier: str) -> None:
    """Record a cohort seen in a ``/courses/<family>/<cohort>/...`` path.

    Writes only when the value changes, so browsing one cohort's pages does
    not rewrite the session on every request.
    """

    session = getattr(request, "session", None)
    if session is None:
        return
    if not _IDENTIFIER.fullmatch(identifier) or len(identifier) > MAX_QUERY_VALUE_CHARS:
        return
    key = f"{COHORT_SESSION_KEY_PREFIX}{course_slug}"
    if session.get(key) != identifier:
        session[key] = identifier


def resolve_delivery_context(
    request: HttpRequest,
    course: Course,
    explicit_identifier: str | None = None,
) -> DeliveryContext:
    """Resolve the delivery context for a shared course page request."""

    authenticated = bool(getattr(request.user, "is_authenticated", False))

    authenticated = bool(getattr(request.user, "is_authenticated", False))

    raw_query_value: str | None = None
    if COHORT_QUERY_KEY in request.GET:
        raw_query_value = request.GET[COHORT_QUERY_KEY] or ""
        values = request.GET.getlist(COHORT_QUERY_KEY)
        if len(values) > 1 or len(raw_query_value) > MAX_QUERY_VALUE_CHARS:
            return DeliveryContext(
                course=course,
                cohort=None,
                enrollment=None,
                source="invalid",
                explicit=True,
                has_multiple_enrollments=False,
                invalid_identifier=raw_query_value[:MAX_QUERY_VALUE_CHARS],
                authenticated=authenticated,
            )
        if _IDENTIFIER.fullmatch(raw_query_value) is None:
            return DeliveryContext(
                course=course,
                cohort=None,
                enrollment=None,
                source="invalid",
                explicit=True,
                has_multiple_enrollments=False,
                invalid_identifier=raw_query_value[:MAX_QUERY_VALUE_CHARS],
                authenticated=authenticated,
            )

    explicit_identifier = explicit_identifier or raw_query_value
    enrolled_cohorts: list[Cohort] = []
    enrollment_by_cohort: dict[int, Enrollment] = {}
    has_multiple_enrollments = False
    if request.user.is_authenticated:
        enrollments = list(
            Enrollment.objects.filter(student=request.user, course__course=course).select_related(
                "course"
            )
        )
        has_multiple_enrollments = len(enrollments) > 1
        for enrollment in enrollments:
            enrolled_cohorts.append(enrollment.course)
            enrollment_by_cohort[enrollment.course_id] = enrollment

    if explicit_identifier is not None:
        # An explicit cohort path or query always wins -- even when it is
        # closed, archived, or differs from the remembered preference.  An
        # unknown identifier never falls back to anything.
        cohort = _course_cohort(course, explicit_identifier, visible_only=False)
        if cohort is None:
            return DeliveryContext(
                course=course,
                cohort=None,
                enrollment=None,
                source="invalid",
                explicit=True,
                has_multiple_enrollments=has_multiple_enrollments,
                invalid_identifier=explicit_identifier,
                authenticated=authenticated,
            )
        return DeliveryContext(
            course=course,
            cohort=cohort,
            enrollment=enrollment_by_cohort.get(cohort.pk),
            source="explicit",
            explicit=True,
            has_multiple_enrollments=has_multiple_enrollments,
            invalid_identifier=None,
            authenticated=authenticated,
        )

    if cohort_path_only(course):
        return _path_only_context(
            request,
            course,
            enrolled_cohorts=enrolled_cohorts,
            enrollment_by_cohort=enrollment_by_cohort,
            has_multiple_enrollments=has_multiple_enrollments,
            authenticated=authenticated,
        )

    remembered = remembered_cohort_identifier(request, course)
    if remembered is not None:
        cohort = _course_cohort(course, remembered, visible_only=True)
        if cohort is not None:
            return DeliveryContext(
                course=course,
                cohort=cohort,
                enrollment=enrollment_by_cohort.get(cohort.pk),
                source="remembered",
                explicit=False,
                has_multiple_enrollments=has_multiple_enrollments,
                invalid_identifier=None,
                authenticated=authenticated,
            )

    if len(enrolled_cohorts) == 1:
        cohort = enrolled_cohorts[0]
        return DeliveryContext(
            course=course,
            cohort=cohort,
            enrollment=enrollment_by_cohort.get(cohort.pk),
            source="sole_enrollment",
            explicit=False,
            has_multiple_enrollments=False,
            invalid_identifier=None,
            authenticated=authenticated,
        )

    return DeliveryContext(
        course=course,
        cohort=None,
        enrollment=None,
        source="chooser",
        explicit=False,
        has_multiple_enrollments=has_multiple_enrollments,
        invalid_identifier=None,
        authenticated=authenticated,
    )


def _path_only_context(
    request: HttpRequest,
    course: Course,
    *,
    enrolled_cohorts: list[Cohort],
    enrollment_by_cohort: dict[int, Enrollment],
    has_multiple_enrollments: bool,
    authenticated: bool,
) -> DeliveryContext:
    """Sole enrollment, then the session cohort, then the newest own delivery."""

    def resolved(cohort: Cohort, source: ContextSource) -> DeliveryContext:
        return DeliveryContext(
            course=course,
            cohort=cohort,
            enrollment=enrollment_by_cohort.get(cohort.pk),
            source=source,
            explicit=False,
            has_multiple_enrollments=has_multiple_enrollments,
            invalid_identifier=None,
            authenticated=authenticated,
        )

    if len(enrolled_cohorts) == 1:
        return resolved(enrolled_cohorts[0], "sole_enrollment")
    remembered = remembered_cohort_identifier(request, course)
    if remembered is not None:
        cohort = _course_cohort(course, remembered, visible_only=True)
        if cohort is not None:
            return resolved(cohort, "remembered")
    visible_enrolled = [cohort for cohort in enrolled_cohorts if cohort.visible]
    if visible_enrolled:
        newest = max(visible_enrolled, key=lambda cohort: (cohort.year, cohort.identifier))
        return resolved(newest, "newest_enrollment")
    return DeliveryContext(
        course=course,
        cohort=None,
        enrollment=None,
        source="chooser",
        explicit=False,
        has_multiple_enrollments=has_multiple_enrollments,
        invalid_identifier=None,
        authenticated=authenticated,
    )


def _course_cohort(course: Course, identifier: str, *, visible_only: bool) -> Cohort | None:
    """One cohort of ``course`` by identifier, read from the shared public cache."""

    course_id = course.pk

    def build() -> Cohort | None:
        cohorts = Cohort.objects.filter(course_id=course_id, identifier=identifier)
        if visible_only:
            cohorts = cohorts.filter(visible=True)
        return cohorts.select_related("course").first()

    return shared_public_value("course-cohort", build, parts=(course_id, identifier, visible_only))


def delivery_choices(course: Course, request: HttpRequest) -> list[Cohort]:
    """The visible cohorts a chooser may offer for one course."""

    course_id = course.pk
    # The visible cohorts are public; only their order (enrolled first) is
    # the reader's, applied below per request.
    choices = list(
        shared_public_value(
            "delivery-choices",
            lambda: list(
                Cohort.objects.filter(course_id=course_id, visible=True).order_by("identifier")
            ),
            parts=(course_id,),
        )
    )
    if request.user.is_authenticated:
        enrolled = set(
            Enrollment.objects.filter(student=request.user, course__course=course).values_list(
                "course_id", flat=True
            )
        )
        # Enrolled cohorts lead the chooser: they are the reader's own
        # deliveries, in identifier order.
        choices.sort(key=lambda cohort: cohort.pk not in enrolled)
    return choices


def context_query(cohort: Cohort | None, course: Course | None = None) -> str:
    """The query string that preserves an explicit context in links.

    Empty for a path-only family: its cohort lives only in the URL path.  A
    caller that already holds the family passes it as ``course`` so the
    cohort's family is never loaded just to answer this.
    """

    if cohort is None or cohort_path_only(course if course is not None else cohort):
        return ""
    return f"?{COHORT_QUERY_KEY}={cohort.identifier}"


__all__ = (
    "COHORT_QUERY_KEY",
    "COHORT_SESSION_KEY_PREFIX",
    "DeliveryContext",
    "context_query",
    "delivery_choices",
    "remember_cohort",
    "remember_cohort_identifier",
    "remembered_cohort_identifier",
    "resolve_delivery_context",
)
