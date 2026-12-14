"""Delivery-context resolution for shared course pages.

A shared module or lesson page is one canonical page for every delivery.  A
cohort lives only in the URL path (``/courses/<family>/<cohort>/...``), never
in a query and never in the session: the cohort-free module and lesson paths
always mean the current edition, and a ``?cohort=`` value is simply ignored.
The context service decides which of the reader's own cohorts the page may
speak about, with this precedence:

1. the reader's sole enrollment, when there is exactly one;
2. the newest visible cohort among a multi-enrolled reader's own deliveries;
3. otherwise no cohort.

There is no switch between cohorts (owner 2026-12-10): a past cohort is
reached by its path.  Whether the page then shows that cohort's deadlines and
the learner's status is a second question -- only while the cohort is running
today (``courses.course_state.cohort_runs_today``); at any other time the
cohort-free pages are the self-paced page, content only.

Context never changes the shared lesson body or the canonical path, and any
authenticated variant marks the response private so it can never be
shared-cached.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from django.http import HttpRequest

from courses.models import Cohort, Course, Enrollment

ContextSource = Literal["sole_enrollment", "newest_enrollment", "none"]


@dataclass(frozen=True, slots=True)
class DeliveryContext:
    """The resolved delivery context for one request on one course."""

    course: Course
    cohort: Cohort | None
    enrollment: Enrollment | None
    source: ContextSource
    has_multiple_enrollments: bool
    authenticated: bool = False
    #: The reader's enrollment in each cohort of the course, by cohort id: all
    #: of them were read to resolve the context, so a page asking about any
    #: cohort of this course needs no further enrollment query.
    enrollments: Mapping[int, Enrollment] = field(default_factory=dict)

    @property
    def varies_response(self) -> bool:
        """Whether this context makes the response private/uncacheable.

        A context-free anonymous lesson stays public-cache eligible;
        authenticated enrollment state must never be shared.
        """

        return self.source != "none" or self.authenticated


def resolve_delivery_context(
    request: HttpRequest,
    course: Course,
    *,
    cohorts_by_id: Mapping[int, Cohort] | None = None,
) -> DeliveryContext:
    """Resolve the delivery context for a shared course page request."""

    authenticated = bool(getattr(request.user, "is_authenticated", False))
    enrolled_cohorts: list[Cohort] = []
    enrollment_by_cohort: dict[int, Enrollment] = {}
    if authenticated:
        from courses.services.learner_state import learner_enrollments, learner_value_active

        if learner_value_active():
            # The learner's rows come from the shared value; the family's
            # public cohort rows come from the shared public cache (keyed by
            # the page-fixed family pk, never per-learner cohort sets).
            snapshots = [
                row for row in learner_enrollments(request.user) if row.family_id == course.pk
            ]
            if snapshots:
                if cohorts_by_id is not None:
                    by_id = cohorts_by_id
                else:
                    from core.shared_public_cache import (
                        CONTENT_VALUE_TTL_SECONDS,
                        COURSE_FAMILIES,
                        shared_public_value,
                    )

                    by_id = shared_public_value(
                        "course-delivery-cohorts",
                        lambda: {
                            cohort.pk: cohort
                            for cohort in Cohort.objects.filter(course_id=course.pk)
                        },
                        parts=(course.pk,),
                        ttl=CONTENT_VALUE_TTL_SECONDS,
                        families=COURSE_FAMILIES,
                        own_generation=COURSE_FAMILIES,
                    )
                for row in snapshots:
                    cohort = by_id.get(row.course_id)
                    if cohort is None:
                        continue
                    enrolled_cohorts.append(cohort)
                    enrollment_by_cohort[row.course_id] = row
        else:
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
            enrollments=enrollment_by_cohort,
        )

    if len(enrolled_cohorts) == 1:
        return resolved(enrolled_cohorts[0], "sole_enrollment")
    visible_enrolled = [cohort for cohort in enrolled_cohorts if cohort.visible]
    if visible_enrolled:
        newest = max(visible_enrolled, key=lambda cohort: (cohort.year, cohort.identifier))
        return resolved(newest, "newest_enrollment")
    return resolved(None, "none")


__all__ = (
    "DeliveryContext",
    "resolve_delivery_context",
)
