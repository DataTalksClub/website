from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from django.db.models import Q

from courses.models.cohort import (
    CourseRegistration,
    Enrollment,
    RegistrationCampaign,
)
from courses.services.learner_state import (
    LEARNER_STATE_TTL_SECONDS,
    LearnerState,
    RegistrationSnapshot,
    _email_stamp_key,
    _user_stamp_key,
    built_learner_state,
    learner_value_active,
)
from courses.services.learner_state import (
    _backend as _learner_backend,
)
from courses.services.learner_state import (
    _entry_key as _learner_entry_key,
)

logger = logging.getLogger(__name__)

COURSE_LIST_VIEWER_VERSION = 1
#: Validated on every read against ``learner_state``'s own user/email stamps, so
#: any Enrollment, CourseRegistration, User.email or watched RegistrationCampaign
#: write retires it immediately; the TTL matches the catalogue's 5-minute window
#: instead of forcing a cold rebuild every 60 seconds.
COURSE_LIST_VIEWER_TTL_SECONDS = max(300, LEARNER_STATE_TTL_SECONDS)
_VIEWER_KEY_PREFIX = "course-list-viewer"
_VIEWER_MEMO_KEY = ("courses.course_list_user_state", "viewer")

CAMPAIGN_LIGHT_ONLY_FIELDS: tuple[str, ...] = (
    "id",
    "slug",
    "title",
    "current_course_id",
    "is_active",
    "registration_baseline_cohort_id",
    "registration_baseline_count",
    "registration_native_start_at",
    "requires_approval",
)


@dataclass(frozen=True, slots=True)
class CourseListViewerState:
    """Narrow per-viewer state for ``GET /courses``: marks + unconfirmed banner."""

    enrolled_course_ids: frozenset[int] = frozenset()
    registered_campaign_ids: frozenset[int] = frozenset()
    unconfirmed_registrations: tuple[RegistrationSnapshot, ...] = ()


_EMPTY_VIEWER_STATE = CourseListViewerState()


def _viewer_entry_key(user_id: Any) -> str:
    return f"{_VIEWER_KEY_PREFIX}:v{COURSE_LIST_VIEWER_VERSION}:{user_id}"


def attach_registration_campaigns(
    courses,
    *,
    campaigns: Iterable[RegistrationCampaign] | None = None,
) -> None:
    if not courses:
        return
    if campaigns is None:
        course_ids = [course.id for course in courses]
        campaigns = (
            RegistrationCampaign.objects.filter(
                current_course_id__in=course_ids,
                is_active=True,
            )
            .only(*CAMPAIGN_LIGHT_ONLY_FIELDS)
            .order_by("id")
        )
    campaign_by_course_id: dict[int, RegistrationCampaign] = {}
    for campaign in campaigns:
        if campaign.current_course_id is not None:
            campaign_by_course_id.setdefault(campaign.current_course_id, campaign)

    for course in courses:
        course.registration_campaign = campaign_by_course_id.get(course.id)


def registration_campaign_ids(courses):
    campaign_ids = []
    for course in courses:
        registration_campaign = getattr(course, "registration_campaign", None)
        if registration_campaign:
            campaign_ids.append(registration_campaign.id)
    return campaign_ids


def normalized_user_email(user) -> str:
    email = getattr(user, "email", "") or ""
    return str(email).strip().lower()


def _viewer_state_from_learner_state(state: LearnerState, email: str) -> CourseListViewerState:
    enrolled = frozenset(enrollment.course_id for enrollment in state.enrollments)
    registered = frozenset(
        reg.campaign_id for reg in state.registrations if reg.email_normalized == email
    )
    unconfirmed_list = [reg for reg in state.registrations if not reg.email_confirmed]
    unconfirmed_list.sort(key=lambda reg: reg.created_at, reverse=True)
    return CourseListViewerState(
        enrolled_course_ids=enrolled,
        registered_campaign_ids=registered,
        unconfirmed_registrations=tuple(unconfirmed_list),
    )


def _snapshot_from_registration_row(row: CourseRegistration) -> RegistrationSnapshot:
    course = row.course
    campaign = row.campaign
    return RegistrationSnapshot(
        id=row.pk,
        user_id=row.user_id,
        campaign_id=row.campaign_id,
        course_id=row.course_id,
        course_slug=course.slug if course is not None else "",
        course_title=course.title if course is not None else "",
        course_identifier=course.identifier if course is not None else "",
        course_requires_approval=bool(course is not None and course.requires_registration_approval),
        family_slug=(course.course.slug if course is not None and course.course_id else ""),
        campaign_slug=campaign.slug,
        campaign_title=campaign.title,
        campaign_current_course_id=campaign.current_course_id,
        campaign_requires_approval=campaign.requires_approval,
        status=row.status,
        email_confirmed=row.email_confirmed,
        email=row.email,
        email_normalized=row.email_normalized,
        accepted_newsletter=row.accepted_newsletter,
        referred_by_id=row.referred_by_id,
        created_at=row.created_at,
        rollover=row.rollover,
    )


def _build_viewer_state_live(user: Any, email: str) -> CourseListViewerState:
    """Read only the 2 indexed tables ``/courses`` needs (enrollments + registrations)."""

    enrolled = frozenset(
        Enrollment.objects.filter(student_id=user.pk).values_list("course_id", flat=True)
    )
    identity = Q(user_id=user.pk) | Q(email_normalized=email) if email else Q(user_id=user.pk)
    registration_rows = list(
        CourseRegistration.objects.filter(identity)
        .select_related("campaign", "course", "course__course")
        .only(
            "id",
            "user_id",
            "campaign_id",
            "course_id",
            "status",
            "email_confirmed",
            "email",
            "email_normalized",
            "accepted_newsletter",
            "referred_by_id",
            "created_at",
            "rollover",
            "campaign__id",
            "campaign__slug",
            "campaign__title",
            "campaign__current_course_id",
            "campaign__requires_approval",
            "course__id",
            "course__course_id",
            "course__slug",
            "course__title",
            "course__identifier",
            "course__requires_registration_approval",
            "course__course__id",
            "course__course__slug",
        )
        .order_by("-created_at", "-pk")
    )
    registered = frozenset(
        row.campaign_id for row in registration_rows if row.email_normalized == email
    )
    unconfirmed = tuple(
        _snapshot_from_registration_row(row) for row in registration_rows if not row.email_confirmed
    )
    return CourseListViewerState(
        enrolled_course_ids=enrolled,
        registered_campaign_ids=registered,
        unconfirmed_registrations=unconfirmed,
    )


def course_list_viewer_state(user: Any) -> CourseListViewerState:
    """Return ``user``'s enrolled/registered marks and unconfirmed registrations.

    Reuses a warm ``LearnerState`` when one is already built in this request or
    present in the default cache; otherwise serves or builds a compact 2-query
    ``CourseListViewerState`` validated by the same ``learner_state`` stamps so
    ``GET /courses`` never pays ``LearnerState``'s 10-query cold build.
    """

    if not getattr(user, "is_authenticated", False) or getattr(user, "pk", None) is None:
        return _EMPTY_VIEWER_STATE

    from core.db_router import request_has_written
    from core.request_cache import current_memo

    email = normalized_user_email(user)
    memo = current_memo()
    wrote = request_has_written()

    if memo is not None and not wrote:
        cached = memo.get(_VIEWER_MEMO_KEY)
        if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == (user.pk, email):
            return cached[1]

    built = built_learner_state(user)
    if built is not None and not wrote:
        derived = _viewer_state_from_learner_state(built, email)
        if memo is not None:
            memo[_VIEWER_MEMO_KEY] = ((user.pk, email), derived)
        return derived

    if not learner_value_active() or wrote:
        live = _build_viewer_state_live(user, email)
        if memo is not None and not wrote:
            memo[_VIEWER_MEMO_KEY] = ((user.pk, email), live)
        return live

    user_key = _user_stamp_key(user.pk)
    email_key = _email_stamp_key(email)
    learner_key = _learner_entry_key(user.pk)
    viewer_key = _viewer_entry_key(user.pk)
    backend = _learner_backend()
    try:
        found = backend.get_many([user_key, email_key, learner_key, viewer_key])
    except Exception:
        logger.warning("course list viewer state read failed", exc_info=True)
        found = {}

    user_stamp = found.get(user_key)
    email_stamp = found.get(email_key)

    learner_entry = found.get(learner_key)
    if (
        isinstance(learner_entry, dict)
        and learner_entry.get("user_id") == user.pk
        and learner_entry.get("user_stamp") == user_stamp
        and learner_entry.get("email_stamp") == email_stamp
        and isinstance(learner_entry.get("state"), LearnerState)
    ):
        derived = _viewer_state_from_learner_state(learner_entry["state"], email)
        if memo is not None:
            memo[_VIEWER_MEMO_KEY] = ((user.pk, email), derived)
        return derived

    viewer_entry = found.get(viewer_key)
    if (
        isinstance(viewer_entry, dict)
        and viewer_entry.get("user_id") == user.pk
        and viewer_entry.get("user_stamp") == user_stamp
        and viewer_entry.get("email_stamp") == email_stamp
        and isinstance(viewer_entry.get("state"), CourseListViewerState)
    ):
        state = viewer_entry["state"]
        if memo is not None:
            memo[_VIEWER_MEMO_KEY] = ((user.pk, email), state)
        return state

    state = _build_viewer_state_live(user, email)
    if not request_has_written():
        try:
            backend.set(
                viewer_key,
                {
                    "user_id": user.pk,
                    "user_stamp": user_stamp,
                    "email_stamp": email_stamp,
                    "state": state,
                },
                COURSE_LIST_VIEWER_TTL_SECONDS,
            )
        except Exception:
            logger.warning("course list viewer state store failed", exc_info=True)
        if memo is not None:
            memo[_VIEWER_MEMO_KEY] = ((user.pk, email), state)
    return state


def course_list_unconfirmed_registrations(user: Any) -> list[RegistrationSnapshot]:
    if not getattr(user, "is_authenticated", False):
        return []
    return list(course_list_viewer_state(user).unconfirmed_registrations)


def registered_campaign_ids(campaign_ids, user):
    if not campaign_ids:
        return set()
    from core.request_cache import current_memo
    from courses.services.viewer_state import viewer_registrations

    wanted = set(campaign_ids)
    if learner_value_active() or current_memo() is not None:
        if current_memo() is not None and not learner_value_active():
            # Keep compatibility when viewer_registrations was already memoized.
            memo = current_memo()
            if memo is not None and _VIEWER_MEMO_KEY in memo:
                return set(course_list_viewer_state(user).registered_campaign_ids) & wanted
            email_normalized = normalized_user_email(user)
            return {
                registration.campaign_id
                for registration in viewer_registrations(user)
                if registration.campaign_id in wanted
                and registration.email_normalized == email_normalized
            }
        return set(course_list_viewer_state(user).registered_campaign_ids) & wanted

    email_normalized = normalized_user_email(user)
    registration_ids = CourseRegistration.objects.filter(
        campaign_id__in=campaign_ids,
        email_normalized=email_normalized,
    ).values_list("campaign_id", flat=True)
    return set(registration_ids)


def mark_registered_course(course, registered_campaign_ids) -> None:
    campaign = getattr(course, "registration_campaign", None)
    course.is_registered = campaign is not None and campaign.id in registered_campaign_ids


def mark_registered_courses(courses, user) -> None:
    if not user.is_authenticated:
        return

    campaign_ids = registration_campaign_ids(courses)
    registered_ids = registered_campaign_ids(campaign_ids, user)
    for course in courses:
        mark_registered_course(course, registered_ids)


def mark_enrolled_courses(courses, user) -> None:
    if not user.is_authenticated:
        return
    if not courses:
        return

    from core.request_cache import current_memo

    if learner_value_active() or current_memo() is not None:
        enrolled_course_ids = course_list_viewer_state(user).enrolled_course_ids
    else:
        course_ids = [course.id for course in courses]
        enrolled_course_ids = frozenset(
            Enrollment.objects.filter(
                student=user,
                course_id__in=course_ids,
            ).values_list("course_id", flat=True)
        )

    for course in courses:
        course.is_enrolled = course.id in enrolled_course_ids
