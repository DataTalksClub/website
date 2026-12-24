"""Per-course Studio operator scope checks.

Global Studio groups (``site_admin``, ``course_operator``) keep platform-wide
course operator access unchanged. ``CourseOperatorScope`` is an additional,
narrower grant path that allows a staff user to operate only the specific
``Course`` family (and its cohorts, campaigns, and launch resources) to which
they are assigned.
"""

from __future__ import annotations

import uuid
from typing import Any

from core.db_router import request_has_written
from core.request_cache import current_memo, memoized

from .identity_resolution import identity_state_eligible
from .studio_authorization import has_explicit_permission
from .studio_roles import STUDIO_ACCESS

GLOBAL_COURSE_STUDIO_GROUPS = ("site_admin", "course_operator")

SCOPED_COURSE_CAPABILITY_KEYS = frozenset(
    {
        "studio.home.read",
        "courses.launch.read",
        "courses.launch.write",
        "courses.self_paced.read",
        "courses.self_paced.open",
        "courses.instructors.read",
        "courses.instructors.set",
    }
)

SCOPED_COURSE_PERMISSIONS = frozenset(
    {
        STUDIO_ACCESS,
        "courses.read_course_launch",
        "courses.manage_course_launch",
    }
)

_SCOPED_IDS_MEMO_PREFIX = ("accounts.course_operator_scope", "course_ids")
_GLOBAL_OP_MEMO_PREFIX = ("accounts.course_operator_scope", "is_global")


def _is_eligible_staff_user(user: Any) -> bool:
    if user is None:
        return False
    if not (
        getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
        and getattr(user, "is_staff", False)
    ):
        return False
    return bool(identity_state_eligible(user))


def is_global_course_operator(user: Any) -> bool:
    """Whether ``user`` holds platform-wide course operator authority."""

    if not _is_eligible_staff_user(user):
        return False
    user_pk = getattr(user, "pk", None)
    memo = current_memo()
    memo_key = (*_GLOBAL_OP_MEMO_PREFIX, user_pk)
    if memo is not None and not request_has_written() and user_pk is not None:
        cached = memo.get(memo_key)
        if isinstance(cached, bool):
            return cached

    if not has_explicit_permission(user, STUDIO_ACCESS):
        verdict = False
    else:
        from django.contrib.auth.models import Group

        if user_pk is None:
            verdict = bool(
                set(user.groups.values_list("name", flat=True)).intersection(
                    GLOBAL_COURSE_STUDIO_GROUPS
                )
            )
        else:
            verdict = Group.objects.filter(
                user__pk=user_pk,
                name__in=GLOBAL_COURSE_STUDIO_GROUPS,
            ).exists()

    if memo is not None and not request_has_written() and user_pk is not None:
        memo[memo_key] = verdict
    return verdict


def scoped_course_ids_for_user(user: Any) -> frozenset[uuid.UUID]:
    """Return the set of ``Course.pk`` values explicitly scoped to ``user``."""

    if not _is_eligible_staff_user(user):
        return frozenset()
    user_pk = getattr(user, "pk", None)
    if user_pk is None:
        return frozenset()
    if getattr(user, "_has_course_operator_scope", None) is False:
        return frozenset()
    memo = current_memo()
    if memo is not None:
        cached_user = memo.get(("accounts.studio_authorization", "user", user_pk))
        if (
            cached_user is not None
            and getattr(cached_user, "_has_course_operator_scope", None) is False
        ):
            return frozenset()

    def _load() -> frozenset[uuid.UUID]:
        from courses.models import CourseOperatorScope

        return frozenset(
            CourseOperatorScope.objects.filter(user_id=user_pk)
            .order_by()
            .values_list("course_id", flat=True)
        )

    return memoized((*_SCOPED_IDS_MEMO_PREFIX, user_pk), _load)


def has_any_course_operator_scope(user: Any) -> bool:
    """Whether ``user`` has at least one per-course operator scope."""

    return bool(scoped_course_ids_for_user(user))


def allowed_course_ids_for_operator(user: Any) -> frozenset[uuid.UUID] | None:
    """Return ``None`` for unrestricted global operators, else scoped Course UUIDs."""

    if is_global_course_operator(user):
        return None
    return scoped_course_ids_for_user(user)


def _normalize_course_id(course_or_id: Any) -> uuid.UUID | None:
    if course_or_id is None:
        return None
    if isinstance(course_or_id, uuid.UUID):
        return course_or_id
    if hasattr(course_or_id, "pk"):
        pk = course_or_id.pk
        if isinstance(pk, uuid.UUID):
            return pk
        try:
            return uuid.UUID(str(pk))
        except (TypeError, ValueError):
            return None
    try:
        return uuid.UUID(str(course_or_id))
    except (TypeError, ValueError):
        return None


def can_operate_course(user: Any, course_or_id: Any) -> bool:
    """Whether ``user`` may operate the given ``Course`` (instance or UUID)."""

    allowed = allowed_course_ids_for_operator(user)
    if allowed is None:
        return True
    course_id = _normalize_course_id(course_or_id)
    if course_id is None:
        return False
    return course_id in allowed


def can_operate_course_slug(user: Any, course_slug: str) -> bool:
    """Whether ``user`` may operate the ``Course`` identified by ``course_slug``."""

    allowed = allowed_course_ids_for_operator(user)
    if allowed is None:
        return True
    if not allowed or not course_slug:
        return False
    from courses.models import Course

    course_id = Course.objects.filter(slug=course_slug).values_list("pk", flat=True).first()
    if course_id is None:
        return False
    return course_id in allowed


def can_operate_cohort(user: Any, cohort: Any) -> bool:
    """Whether ``user`` may operate ``cohort`` (via global role or parent Course scope)."""

    allowed = allowed_course_ids_for_operator(user)
    if allowed is None:
        return True
    course_id = getattr(cohort, "course_id", None)
    if course_id is None:
        return False
    return course_id in allowed


def can_operate_campaign(user: Any, campaign: Any) -> bool:
    """Whether ``user`` may operate ``campaign`` (via global role or its Course).

    The promoted cohort decides while there is one.  A stopped campaign belongs
    to the family it last promoted; one stopped before that was recorded falls
    back to the public family binding.
    """

    allowed = allowed_course_ids_for_operator(user)
    if allowed is None:
        return True
    if not allowed:
        return False
    current_course = getattr(campaign, "current_course", None)
    if current_course is not None:
        return can_operate_cohort(user, current_course)
    if campaign.owning_course_id is not None:
        return campaign.owning_course_id in allowed

    from courses.services.registration_campaigns import campaign_family

    family = campaign_family(campaign)
    return family is not None and family.pk in allowed
