"""Context builder for the authenticated branch of ``/`` (issue: signed-in home).

Every query here is grounded in ``_docs/design/specs/signed-in-home.md``: the
"my courses" union (§4), the first-unread-unit resume rule (§4, reusing the
annotation pattern from ``courses/views/module.py:36-45``), the state-filtered
deadline union (§4, following ``courses/deadline_reminder_queries.py`` rather
than the unfiltered ``add_course_homepage_info`` reminder path), and the four
states with their exact copy (§5).

The view (``core/views.home``) owns the authentication branch; this module
owns every query because every model it touches is courses-owned
(``_docs/architecture/app-boundaries.md``).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Count,
    DateTimeField,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone

from accounts.home_dismissals import (
    CHECKLIST_DISMISSED,
    CHECKLIST_SKIP_COURSE,
    CHECKLIST_SKIP_PROFILE,
    CHECKLIST_SKIP_SLACK,
    HOME_DISMISSAL_KEYS,
)
from core.home_content import event_time_display
from core.shared_public_cache import (
    CONTENT_VALUE_TTL_SECONDS,
)
from core.ttl_cache import TieredTTLCache
from course_management.mail_payloads import normalized_user_email
from courses.course_page_content import SubmissionProgress
from courses.models.cohort import (
    Cohort,
    Course,
    CourseRegistration,
    CurriculumFormat,
    DeliveryMode,
    Enrollment,
    RegistrationCampaign,
)
from courses.models.curriculum import Unit, UnitReadState
from courses.models.homework import Homework, HomeworkState, Submission
from courses.models.learner_profile import (
    LearnerProfile,
    learner_profile_for,
    profile_field_default,
)
from courses.models.project import Project, ProjectState, ProjectSubmission
from courses.models.shared_curriculum import SharedLessonReadState, SharedModule
from courses.registration_wall import application_status
from courses.services.registration_campaigns import campaign_slug_in_registration_url
from courses.services.viewer_state import viewer_enrollments, viewer_registrations
from courses.views.url_utils import canonical_cohort_url_kwargs, cohort_url
from events.queries import upcoming_event_links

# The onboarding checklist's server-persisted keys are owned by ``accounts``
# (``accounts/home_dismissals.py``), since ``home_dismissals`` is an accounts
# field; re-exported here so callers that only know this module keep working.
__all__ = [
    "HOME_DISMISSAL_KEYS",
    "CHECKLIST_SKIP_COURSE",
    "CHECKLIST_SKIP_SLACK",
    "CHECKLIST_SKIP_PROFILE",
    "CHECKLIST_DISMISSED",
    "build_member_home_context",
    "member_home_context",
    "profile_is_complete",
]

# Defaults named in §13-Q8, kept as one-constant knobs.
DUE_SOON_WINDOW_DAYS = 14
DUE_SOON_CAP = 6
DISCOVER_CAP_STATE_1 = 4
DISCOVER_CAP_OTHER_STATES = 3
EVENTS_CAP = 3


def profile_is_complete(user) -> bool:
    """Derived, never a flag (§7.1.2): the three onboarding-owned fields are set."""

    from courses.models.learner_profile import learner_profile_for, profile_field_default

    profile = learner_profile_for(user)
    if profile is None:
        return bool(
            profile_field_default("certificate_name")
            and profile_field_default("country")
            and profile_field_default("registration_role")
        )
    return bool(profile.certificate_name and profile.country and profile.registration_role)


@dataclass(frozen=True, slots=True)
class DeadlineItem:
    due: object
    title: str
    url: str
    cohort_title: str


@dataclass
class CohortCard:
    cohort: Cohort
    course_url: str
    kind: str  # "active" | "upcoming" | "finished"
    progress: object | None = None
    next_deadline: DeadlineItem | None = None
    cta_label: str = ""
    cta_url: str = ""
    total_score: int | None = None
    certificate_url: str | None = None
    next_edition_campaign: object | None = None
    #: A self-paced edition: modules read and the "next cohort" choice
    #: (``courses.services.self_paced.SelfPacedCard``).
    self_paced: object | None = None
    #: A finished, uncertified edition whose family runs self-paced while the
    #: next cohort is not open: offer "Continue self-paced and join the next cohort".
    offers_self_paced: bool = False


@dataclass
class DiscoverCard:
    title: str
    cohort_label: str
    start_display: str
    url: str


@dataclass
class CourseApplication:
    """An application the member is waiting on or was refused, listed apart from courses."""

    title: str
    cohort_label: str
    status: str
    status_label: str
    url: str
    family_id: Any = None


@dataclass(frozen=True, slots=True)
class _HomeworkMeta:
    id: int
    course_id: int
    slug: str
    title: str
    state: str
    due_date: Any


@dataclass(frozen=True, slots=True)
class _ProjectMeta:
    id: int
    course_id: int
    slug: str
    title: str
    state: str
    submission_due_date: Any
    peer_review_due_date: Any


@dataclass(frozen=True, slots=True)
class _CourseMeta:
    id: Any
    pk: Any
    slug: str
    title: str
    visible: bool


@dataclass(frozen=True, slots=True)
class _CohortMeta:
    id: int
    pk: int
    course_id: Any
    course: _CourseMeta | None
    slug: str
    identifier: str
    year: int
    title: str
    start_date: Any
    end_date: Any
    registration_url: str
    delivery_mode: str
    curriculum_format: str
    visible: bool
    finished: bool
    first_homework_scored: bool
    requires_registration_approval: bool


@dataclass(frozen=True, slots=True)
class _CampaignMeta:
    id: int
    pk: int
    slug: str
    title: str
    current_course_id: int | None
    current_course: _CohortMeta | None
    is_active: bool
    edition_label: str
    requires_approval: bool


@dataclass(slots=True)
class _MemberEnrollment:
    id: int
    pk: int
    student_id: Any
    course_id: int
    course: Any
    total_score: int
    certificate_url: str


@dataclass(slots=True)
class _MemberRegistration:
    id: int
    pk: int
    campaign_id: int
    campaign: Any
    course_id: int | None
    course: Any
    user_id: Any
    email_normalized: str
    email_confirmed: bool
    status: str
    rollover: bool
    created_at: Any
    updated_at: Any
    rolled_over_at: Any


@dataclass(frozen=True, slots=True)
class _UnitMeta:
    id: int
    module_slug: str
    unit_slug: str


@dataclass(frozen=True, slots=True)
class _PublicHomeCatalogue:
    """Viewer-independent course, campaign, curriculum and coursework structure for ``/``.

    Kept in one ``prefetch=False`` shared-public entry keyed on ``COURSE_FAMILIES``
    alone so signed-in ``GET /`` never pollutes the ``/`` path-prefetch manifest
    with per-user cohort sets, curriculum ids or hourly discover buckets.
    """

    cohorts: tuple[_CohortMeta, ...]
    cohorts_by_id: dict[int, _CohortMeta]
    cohort_urls: dict[int, str]
    campaigns_by_id: dict[int, _CampaignMeta]
    active_campaigns_by_slug: dict[str, _CampaignMeta]
    campaign_family_ids: dict[int, Any]
    self_paced_family_ids: frozenset[Any]
    curriculum_modules_by_family: dict[Any, tuple[tuple[int, int], ...]]
    homeworks_by_cohort: dict[int, tuple[_HomeworkMeta, ...]]
    projects_by_cohort: dict[int, tuple[_ProjectMeta, ...]]
    units_by_cohort: dict[int, tuple[_UnitMeta, ...]]


@dataclass(slots=True)
class _LearnerActivity:
    submitted_hw_ids: set[int]
    submitted_project_ids: set[int]
    handed_in_project_ids: set[int]
    read_unit_ids: set[int]
    read_lessons_by_module: dict[int, int]
    slack_joined: bool | None
    profile_complete: bool | None = None


def _build_public_catalogue() -> _PublicHomeCatalogue:
    courses_by_id: dict[Any, _CourseMeta] = {}
    family_ids_by_slug: dict[str, Any] = {}
    for cid, slug, title, visible in Course.objects.values_list("id", "slug", "title", "visible"):
        courses_by_id[cid] = _CourseMeta(cid, cid, slug, title, bool(visible))
        family_ids_by_slug[slug] = cid

    cohorts_list: list[_CohortMeta] = []
    cohorts_by_id: dict[int, _CohortMeta] = {}
    cohort_urls: dict[int, str] = {}
    for (
        coh_id,
        course_id,
        slug,
        identifier,
        year,
        title,
        start_date,
        end_date,
        registration_url,
        delivery_mode,
        curriculum_format,
        visible,
        finished,
        first_homework_scored,
        requires_registration_approval,
    ) in Cohort.objects.order_by("-id").values_list(
        "id",
        "course_id",
        "slug",
        "identifier",
        "year",
        "title",
        "start_date",
        "end_date",
        "registration_url",
        "delivery_mode",
        "curriculum_format",
        "visible",
        "finished",
        "first_homework_scored",
        "requires_registration_approval",
    ):
        course_meta = courses_by_id.get(course_id)
        cohort_meta = _CohortMeta(
            id=coh_id,
            pk=coh_id,
            course_id=course_id,
            course=course_meta,
            slug=slug,
            identifier=identifier,
            year=year,
            title=title,
            start_date=start_date,
            end_date=end_date,
            registration_url=registration_url,
            delivery_mode=delivery_mode,
            curriculum_format=curriculum_format,
            visible=bool(visible),
            finished=bool(finished),
            first_homework_scored=bool(first_homework_scored),
            requires_registration_approval=bool(requires_registration_approval),
        )
        cohorts_list.append(cohort_meta)
        cohorts_by_id[coh_id] = cohort_meta
        if course_meta is not None:
            cohort_urls[coh_id] = f"/courses/{course_meta.slug}/{identifier}"
        else:
            cohort_urls[coh_id] = cohort_url(cohort_meta)  # type: ignore[arg-type]

    cohorts = tuple(cohorts_list)

    url_family_by_slug: dict[str, Any] = {}
    for cohort in reversed(cohorts):
        if cohort.course_id is not None:
            url_slug = campaign_slug_in_registration_url(cohort.registration_url)
            if url_slug:
                url_family_by_slug.setdefault(url_slug, cohort.course_id)

    active_campaigns_by_slug: dict[str, _CampaignMeta] = {}
    campaigns_by_id: dict[int, _CampaignMeta] = {}
    campaign_family_ids: dict[int, Any] = {}
    for (
        camp_id,
        slug,
        title,
        current_course_id,
        is_active,
        edition_label,
        requires_approval,
    ) in RegistrationCampaign.objects.order_by("id").values_list(
        "id",
        "slug",
        "title",
        "current_course_id",
        "is_active",
        "edition_label",
        "requires_approval",
    ):
        promoted = cohorts_by_id.get(current_course_id) if current_course_id is not None else None
        fam_id = promoted.course_id if promoted is not None else None
        if fam_id is None:
            fam_id = url_family_by_slug.get(slug) or family_ids_by_slug.get(slug)
        campaign_meta = _CampaignMeta(
            id=camp_id,
            pk=camp_id,
            slug=slug,
            title=title,
            current_course_id=current_course_id,
            current_course=promoted,
            is_active=bool(is_active),
            edition_label=edition_label,
            requires_approval=bool(requires_approval),
        )
        campaigns_by_id[camp_id] = campaign_meta
        campaign_family_ids[camp_id] = fam_id
        if campaign_meta.is_active:
            active_campaigns_by_slug.setdefault(slug, campaign_meta)

    self_paced_family_ids = frozenset(
        c.course_id
        for c in cohorts
        if c.course_id is not None
        and c.delivery_mode == DeliveryMode.SELF_PACED
        and c.visible
        and not c.finished
    )

    published_lessons = Q(lessons__published=True, lessons__retired_at__isnull=True)
    raw_modules: dict[Any, list[tuple[int, int]]] = {}
    for family_id, module_id, lesson_count in (
        SharedModule.objects.filter(published=True, retired_at__isnull=True)
        .annotate(lesson_count=Count("lessons", filter=published_lessons))
        .order_by("position", "id")
        .values_list("curriculum__course_id", "id", "lesson_count")
    ):
        raw_modules.setdefault(family_id, []).append((module_id, lesson_count))

    raw_homeworks: dict[int, list[_HomeworkMeta]] = {}
    raw_projects: dict[int, list[_ProjectMeta]] = {}
    raw_units_sortable: dict[int, list[tuple[int, int, _UnitMeta]]] = {}

    hw_branch = (
        Homework.objects.order_by()
        .annotate(
            _kind=Value(1, output_field=IntegerField()),
            _peer_due=Value(None, output_field=DateTimeField()),
            _extra_slug=Value("", output_field=CharField()),
            _pos1=Value(0, output_field=IntegerField()),
            _pos2=Value(0, output_field=IntegerField()),
        )
        .values_list(
            "_kind",
            "id",
            "course_id",
            "slug",
            "title",
            "state",
            "due_date",
            "_peer_due",
            "_extra_slug",
            "_pos1",
            "_pos2",
        )
    )
    proj_branch = (
        Project.objects.order_by()
        .annotate(
            _kind=Value(2, output_field=IntegerField()),
            _extra_slug=Value("", output_field=CharField()),
            _pos1=Value(0, output_field=IntegerField()),
            _pos2=Value(0, output_field=IntegerField()),
        )
        .values_list(
            "_kind",
            "id",
            "course_id",
            "slug",
            "title",
            "state",
            "submission_due_date",
            "peer_review_due_date",
            "_extra_slug",
            "_pos1",
            "_pos2",
        )
    )
    unit_branch = (
        Unit.objects.order_by()
        .annotate(
            _kind=Value(3, output_field=IntegerField()),
            _title=Value("", output_field=CharField()),
            _state=Value("", output_field=CharField()),
            _due=Value(None, output_field=DateTimeField()),
            _peer_due=Value(None, output_field=DateTimeField()),
        )
        .values_list(
            "_kind",
            "id",
            "module__cohort_id",
            "slug",
            "_title",
            "_state",
            "_due",
            "_peer_due",
            "module__slug",
            "module__position",
            "position",
        )
    )
    for (
        kind,
        item_id,
        cid,
        slug,
        title,
        state,
        due1,
        due2,
        extra_slug,
        pos1,
        pos2,
    ) in hw_branch.union(proj_branch, unit_branch, all=True):
        if kind == 1:
            raw_homeworks.setdefault(cid, []).append(
                _HomeworkMeta(item_id, cid, slug, title, state, due1)
            )
        elif kind == 2:
            raw_projects.setdefault(cid, []).append(
                _ProjectMeta(item_id, cid, slug, title, state, due1, due2)
            )
        else:
            raw_units_sortable.setdefault(cid, []).append(
                (pos1, pos2, _UnitMeta(item_id, extra_slug, slug))
            )

    for items in raw_homeworks.values():
        items.sort(key=lambda h: (h.due_date is None, h.due_date, h.id))
    for items in raw_projects.values():
        items.sort(key=lambda p: p.id)
    raw_units: dict[int, tuple[_UnitMeta, ...]] = {
        cid: tuple(meta for _, _, meta in sorted(items, key=lambda x: (x[0], x[1], x[2].id)))
        for cid, items in raw_units_sortable.items()
    }

    return _PublicHomeCatalogue(
        cohorts=cohorts,
        cohorts_by_id=cohorts_by_id,
        cohort_urls=cohort_urls,
        campaigns_by_id=campaigns_by_id,
        active_campaigns_by_slug=active_campaigns_by_slug,
        campaign_family_ids=campaign_family_ids,
        self_paced_family_ids=self_paced_family_ids,
        curriculum_modules_by_family={k: tuple(v) for k, v in raw_modules.items()},
        homeworks_by_cohort={k: tuple(v) for k, v in raw_homeworks.items()},
        projects_by_cohort={k: tuple(v) for k, v in raw_projects.items()},
        units_by_cohort=raw_units,
    )


_PUBLIC_CATALOGUE_CACHE_LABELS = frozenset(
    {
        "courses.course",
        "courses.cohort",
        "courses.registrationcampaign",
        "courses.sharedcurriculum",
        "courses.sharedmodule",
        "courses.sharedlesson",
        "courses.homework",
        "courses.project",
        "courses.unit",
        "courses.module",
        "courses.cohortsharedmodule",
    }
)
_PUBLIC_CATALOGUE_CACHE: TieredTTLCache[str, _PublicHomeCatalogue] = TieredTTLCache(
    "courses.member_home.public_catalogue",
    ttl_seconds=30.0,
    shared_ttl_seconds=float(CONTENT_VALUE_TTL_SECONDS),
    invalidated_by_labels=_PUBLIC_CATALOGUE_CACHE_LABELS,
)


def _public_home_catalogue() -> _PublicHomeCatalogue:
    from django.conf import settings

    from core.request_cache import current_memo, memoized

    def _load() -> _PublicHomeCatalogue:
        if not getattr(settings, "ANONYMOUS_PAGE_CACHE_ENABLED", False):
            return _build_public_catalogue()
        return _PUBLIC_CATALOGUE_CACHE.get_or_compute("default", _build_public_catalogue)

    if current_memo() is None:
        return _load()
    return memoized("courses.member_home.public_catalogue", _load)


def _warm_learner_state_if_cached(user: Any) -> Any:
    """Return ``user``'s ``LearnerState`` when already warm in Redis/memo, else ``None``.

    Never triggers ``_build_state`` (which reads answers, drafts and invite
    codes the member home never uses), so a cold miss stays lean while a member
    arriving from a course/cohort/lesson page reuses their warm state in one
    ``get_many`` with zero duplicate learner SQL.
    """

    if not getattr(user, "is_authenticated", False) or getattr(user, "pk", None) is None:
        return None
    from core.db_router import request_has_written
    from core.request_cache import current_memo
    from courses.services import learner_state as ls

    if not ls.learner_value_active() or request_has_written():
        return None
    built = ls.built_learner_state(user)
    if built is not None:
        return built
    memo = current_memo()
    if memo is None:
        return None
    if memo.get("courses.member_home.learner_state_checked"):
        return None
    email = ls._normalized_email(user)
    user_key = ls._user_stamp_key(user.pk)
    email_key = ls._email_stamp_key(email)
    entry_key = ls._entry_key(user.pk)
    try:
        found = ls._backend().get_many([user_key, email_key, entry_key])
    except Exception:
        return None
    entry = found.get(entry_key)
    if (
        isinstance(entry, dict)
        and entry.get("user_id") == user.pk
        and entry.get("user_stamp") == found.get(user_key)
        and entry.get("email_stamp") == found.get(email_key)
        and isinstance(entry.get("state"), ls.LearnerState)
    ):
        state = entry["state"]
        memo[ls._MEMO_KEY] = state
        return state
    return None


def _project_activity_branch(
    qs: Any,
    *,
    kind: int,
    val_field: str | None = None,
    flag_expr: Any = None,
    padded: bool = False,
) -> Any:
    val_expr = F(val_field) if val_field is not None else Value(1, output_field=IntegerField())
    if flag_expr is None:
        flag_expr = Value(1, output_field=IntegerField())
    if not padded:
        return qs.annotate(
            _kind=Value(kind, output_field=IntegerField()),
            _val=val_expr,
            _flag=flag_expr,
        ).values_list("_kind", "_val", "_flag")
    return qs.annotate(
        _kind=Value(kind + 2, output_field=IntegerField()),
        _val=val_expr,
        _course_id=Value(0, output_field=IntegerField()),
        _campaign_id=Value(0, output_field=IntegerField()),
        _email_confirmed=Value(False, output_field=BooleanField()),
        _email_normalized=Value("", output_field=CharField()),
        _status=Value("", output_field=CharField()),
        _flag=flag_expr,
        _certificate_url=Value("", output_field=CharField()),
        _rollover=Value(False, output_field=BooleanField()),
        _created_at=Value(None, output_field=DateTimeField()),
        _updated_at=Value(None, output_field=DateTimeField()),
        _rolled_over_at=Value(None, output_field=DateTimeField()),
    ).values_list(
        "_kind",
        "_val",
        "_course_id",
        "_campaign_id",
        "_email_confirmed",
        "_email_normalized",
        "_status",
        "_flag",
        "_certificate_url",
        "_rollover",
        "_created_at",
        "_updated_at",
        "_rolled_over_at",
    )


def _activity_branches(
    user: Any,
    *,
    need_hw: bool,
    need_proj: bool,
    need_units: bool,
    need_lessons: bool,
    need_slack: bool,
    need_profile: bool,
    padded: bool = False,
) -> tuple[list[Any], bool | None, bool | None]:
    branches: list[Any] = []
    slack_joined: bool | None = False if need_slack else None
    profile_complete: bool | None = None

    if need_hw:
        branches.append(
            _project_activity_branch(
                Submission.objects.filter(student=user).order_by(),
                kind=1,
                val_field="homework_id",
                padded=padded,
            )
        )
    if need_proj:
        branches.append(
            _project_activity_branch(
                ProjectSubmission.objects.filter(student=user).order_by(),
                kind=2,
                val_field="project_id",
                flag_expr=Case(
                    When(volunteer_review_only=True, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                ),
                padded=padded,
            )
        )
    if need_units:
        branches.append(
            _project_activity_branch(
                UnitReadState.objects.filter(user=user).order_by(),
                kind=3,
                val_field="unit_id",
                padded=padded,
            )
        )
    if need_lessons:
        branches.append(
            _project_activity_branch(
                SharedLessonReadState.objects.filter(
                    user=user,
                    shared_lesson__published=True,
                    shared_lesson__retired_at__isnull=True,
                ).order_by(),
                kind=4,
                val_field="shared_lesson__module_id",
                padded=padded,
            )
        )
    if need_slack:
        from slack_access.models import Application as SlackApplication
        from slack_access.models import Membership as SlackMembership

        branches.append(
            _project_activity_branch(
                SlackMembership.objects.filter(
                    user_id=user.pk,
                    present=True,
                    banned_at__isnull=True,
                ).order_by(),
                kind=5,
                padded=padded,
            )
        )
        branches.append(
            _project_activity_branch(
                SlackApplication.objects.filter(
                    user_id=user.pk,
                    state__in=("pending", "approved", "joined"),
                ).order_by(),
                kind=5,
                padded=padded,
            )
        )
    if need_profile:
        if LearnerProfile.user.field.remote_field.is_cached(user):
            cached_profile = learner_profile_for(user)
            if cached_profile is None:
                profile_complete = bool(
                    profile_field_default("certificate_name")
                    and profile_field_default("country")
                    and profile_field_default("registration_role")
                )
            else:
                profile_complete = bool(
                    cached_profile.certificate_name
                    and cached_profile.country
                    and cached_profile.registration_role
                )
        else:
            profile_complete = bool(
                profile_field_default("certificate_name")
                and profile_field_default("country")
                and profile_field_default("registration_role")
            )
            branches.append(
                _project_activity_branch(
                    LearnerProfile.objects.filter(user=user)
                    .exclude(certificate_name__isnull=True)
                    .exclude(certificate_name="")
                    .exclude(country="")
                    .exclude(registration_role="")
                    .order_by(),
                    kind=6,
                    padded=padded,
                )
            )

    return branches, slack_joined, profile_complete


def _load_learner_activity(
    user: Any,
    *,
    need_hw: bool,
    need_proj: bool,
    need_units: bool,
    need_lessons: bool,
    need_slack: bool,
    need_profile: bool = False,
    warm_state: Any = None,
) -> _LearnerActivity:
    """Fetch all required per-member activity flags in at most one SQL statement."""

    submitted_hw_ids: set[int] = set()
    submitted_project_ids: set[int] = set()
    handed_in_project_ids: set[int] = set()
    read_unit_ids: set[int] = set()
    read_lessons_by_module: dict[int, int] = {}
    slack_joined: bool | None = None
    profile_complete: bool | None = None

    if warm_state is not None:
        if need_hw:
            submitted_hw_ids = set(warm_state.submissions)
            need_hw = False
        if need_proj:
            held_projects = warm_state.project_submissions
            if not held_projects:
                need_proj = False
            elif all(not ps.volunteer_review_only for ps in held_projects.values()):
                submitted_project_ids = set(held_projects)
                handed_in_project_ids = set(held_projects)
                need_proj = False
        if need_units:
            read_unit_ids = set(warm_state.read_units)
            need_units = False
        if need_lessons:
            for mod_id in warm_state.read_lessons.values():
                read_lessons_by_module[mod_id] = read_lessons_by_module.get(mod_id, 0) + 1
            need_lessons = False
        if need_slack:
            slack_joined = bool(warm_state.slack_joined)
            need_slack = False

    branches, branch_slack, profile_complete = _activity_branches(
        user,
        need_hw=need_hw,
        need_proj=need_proj,
        need_units=need_units,
        need_lessons=need_lessons,
        need_slack=need_slack,
        need_profile=need_profile,
        padded=False,
    )
    if branch_slack is not None:
        slack_joined = branch_slack

    if branches:
        combined = branches[0] if len(branches) == 1 else branches[0].union(*branches[1:], all=True)
        for kind, item_id, flag in combined:
            if kind == 1:
                submitted_hw_ids.add(int(item_id))
            elif kind == 2:
                pid = int(item_id)
                submitted_project_ids.add(pid)
                if flag:
                    handed_in_project_ids.add(pid)
            elif kind == 3:
                read_unit_ids.add(int(item_id))
            elif kind == 4:
                mid = int(item_id)
                read_lessons_by_module[mid] = read_lessons_by_module.get(mid, 0) + 1
            elif kind == 5:
                slack_joined = True
            elif kind == 6:
                profile_complete = True

    return _LearnerActivity(
        submitted_hw_ids=submitted_hw_ids,
        submitted_project_ids=submitted_project_ids,
        handed_in_project_ids=handed_in_project_ids,
        read_unit_ids=read_unit_ids,
        read_lessons_by_module=read_lessons_by_module,
        slack_joined=slack_joined,
        profile_complete=profile_complete,
    )


APPLICATION_STATUS_LABELS = {
    CourseRegistration.Status.PENDING: "Under review",
    CourseRegistration.Status.REJECTED: "Not accepted",
}


def is_open_application(registration: CourseRegistration) -> bool:
    """A registration that is an application not (yet) approved.

    Only an offer that asks for approval makes ``status`` an application state
    (``courses.registration_wall.application_status``); such a row is not a
    course the member is in, so it never becomes a course card.
    """

    return application_status(registration) in APPLICATION_STATUS_LABELS


def course_applications(
    user,
    enrolled_cohort_ids: set[int],
    *,
    registrations: list[CourseRegistration] | None = None,
    catalogue: _PublicHomeCatalogue | None = None,
) -> list[CourseApplication]:
    """The member's open applications, newest first, for the "Your courses" block.

    An unconfirmed row waits in the confirm-your-email block instead.  A stale
    row is dropped: one for a finished cohort, or an unbound one whose campaign
    has closed.  An enrollment in the row's cohort makes it a course, not an
    application.
    """

    rows = viewer_registrations(user) if registrations is None else registrations
    applications: list[CourseApplication] = []
    for row in rows:
        if not row.email_confirmed or not is_open_application(row):
            continue
        cohort = row.course
        if cohort is not None:
            if cohort.finished or cohort.pk in enrolled_cohort_ids:
                continue
            family = cohort.course
            family_id = cohort.course_id
            title = family.title if family is not None else cohort.title
            cohort_label = f"{cohort.identifier} cohort"
            url = (
                reverse("course_family", args=[family.slug])
                if family is not None and family.visible
                else (
                    catalogue.cohort_urls.get(cohort.pk) or cohort_url(cohort)
                    if catalogue is not None
                    else cohort_url(cohort)
                )
            )
        else:
            if not row.campaign.is_active:
                continue
            title = row.campaign.title
            current_id = row.campaign.current_course_id
            if current_id is None:
                current = None
            elif catalogue is not None:
                current = catalogue.cohorts_by_id.get(current_id)
            else:
                current = row.campaign.current_course
            family_id = current.course_id if current is not None else None
            cohort_label = row.campaign.edition_label or "Next cohort"
            url = reverse("registration_campaign", args=[row.campaign.slug])
        applications.append(
            CourseApplication(
                title=title,
                cohort_label=cohort_label,
                status=row.status,
                status_label=APPLICATION_STATUS_LABELS[row.status],
                url=url,
                family_id=family_id,
            )
        )
    return applications


def classify_cohort(cohort: Cohort, today) -> str:
    """The derived state a cohort is in, per §4: no state column exists."""

    if cohort.finished:
        return "finished"
    if cohort.registration_url and cohort.start_date and today < cohort.start_date:
        return "upcoming"
    return "active"


def my_cohorts(user) -> list[Cohort]:
    """The union of enrolled and registered cohorts (§4): neither alone is enough."""

    from core.request_cache import current_memo, memoized

    def _load() -> list[Cohort]:
        if current_memo() is not None:
            return _my_cohorts_from_viewer(user)
        return _my_cohorts_live(user)

    memo = current_memo()
    if memo is None:
        return _load()
    # The member home reads its cohorts for the cards, the checklist and the
    # applications; one memo entry serves the whole request instead of
    # re-deriving the union.
    return memoized(f"courses.member_home.cohorts:{user.pk}", _load)


def _my_cohorts_from_viewer(
    user,
    *,
    catalogue: _PublicHomeCatalogue | None = None,
    enrollments_list: list[Any] | None = None,
    registrations: list[CourseRegistration] | None = None,
) -> list[Cohort]:
    """The union from the request's viewer snapshots and shared catalogue."""

    resolved_enrollments = (
        viewer_enrollments(user) if enrollments_list is None else enrollments_list
    )
    resolved_registrations = viewer_registrations(user) if registrations is None else registrations
    by_id: dict[int, Cohort] = {}
    for enrollment in resolved_enrollments:
        cohort = getattr(enrollment, "course", None)
        if isinstance(cohort, Cohort):
            by_id[enrollment.course_id] = cohort
        elif catalogue is not None and enrollment.course_id in catalogue.cohorts_by_id:
            by_id[enrollment.course_id] = catalogue.cohorts_by_id[enrollment.course_id]
    missing_ids: set[int] = set()
    for r in resolved_registrations:
        if not r.course_id or r.course_id in by_id or is_open_application(r):
            continue
        loaded_cohort = r._state.fields_cache.get("course") if hasattr(r, "_state") else r.course
        if loaded_cohort is not None and (
            not isinstance(loaded_cohort, Cohort) or "course" in loaded_cohort._state.fields_cache
        ):
            by_id[r.course_id] = loaded_cohort
        else:
            missing_ids.add(r.course_id)
    if missing_ids:
        cat = _public_home_catalogue() if catalogue is None else catalogue
        still_missing: list[int] = []
        for cid in sorted(missing_ids):
            found = cat.cohorts_by_id.get(cid)
            if found is not None:
                by_id[cid] = found
            else:
                still_missing.append(cid)
        if still_missing:
            for cohort in Cohort.objects.filter(id__in=still_missing).select_related("course"):
                by_id[cohort.id] = cohort
    else:
        missing_family_ids = [c.id for c in by_id.values() if not c.course_id]
        if missing_family_ids:
            for cohort in Cohort.objects.filter(id__in=missing_family_ids).select_related("course"):
                by_id[cohort.id] = cohort
    return list(by_id.values())


def _my_cohorts_live(user) -> list[Cohort]:
    """The union from live queries (outside a request)."""

    email_normalized = normalized_user_email(user)
    enrolled_ids = Enrollment.objects.filter(student=user).values("course_id")
    # An application not (yet) approved is not a course (``is_open_application``).
    registered_ids = (
        CourseRegistration.objects.filter(Q(user=user) | Q(email_normalized=email_normalized))
        .exclude(
            Q(status__in=list(APPLICATION_STATUS_LABELS))
            & (Q(campaign__requires_approval=True) | Q(course__requires_registration_approval=True))
        )
        .values("course_id")
    )
    return list(
        Cohort.objects.filter(Q(id__in=enrolled_ids) | Q(id__in=registered_ids))
        .select_related("course")
        .distinct()
    )


def resume_targets_for_cohorts(
    user,
    cohorts: list[Cohort],
    *,
    catalogue: _PublicHomeCatalogue | None = None,
    read_unit_ids: set[int] | None = None,
) -> dict[int, tuple[str, str]]:
    """Batch ``resume_target`` across ``cohorts`` using the shared unit structure."""

    cat = _public_home_catalogue() if catalogue is None else catalogue
    targets: dict[int, tuple[str, str]] = {}
    module_cohorts = [c for c in cohorts if c.curriculum_format == CurriculumFormat.MODULES]
    for cohort in cohorts:
        if cohort.curriculum_format != CurriculumFormat.MODULES:
            targets[cohort.id] = (
                "Open course",
                cat.cohort_urls.get(cohort.id) or cohort_url(cohort),
            )
    if not module_cohorts:
        return targets

    all_unit_ids = [
        unit.id for cohort in module_cohorts for unit in cat.units_by_cohort.get(cohort.id, ())
    ]
    if not all_unit_ids:
        for cohort in module_cohorts:
            targets[cohort.id] = (
                "Open course",
                cat.cohort_urls.get(cohort.id) or cohort_url(cohort),
            )
        return targets

    if read_unit_ids is None:
        read_ids = set(
            UnitReadState.objects.filter(user=user, unit_id__in=all_unit_ids).values_list(
                "unit_id", flat=True
            )
        )
    else:
        read_ids = read_unit_ids

    for cohort in module_cohorts:
        cid = cohort.id
        units = cat.units_by_cohort.get(cid, ())
        next_unit = next((u for u in units if u.id not in read_ids), None)
        if next_unit is None:
            targets[cid] = ("Open course", cat.cohort_urls.get(cid) or cohort_url(cohort))
        else:
            any_read = any(u.id in read_ids for u in units)
            label = "Continue" if any_read else "Start course"
            unit_url = (
                f"/courses/{cohort.course.slug}/{cohort.identifier}"
                f"/modules/{next_unit.module_slug}/{next_unit.unit_slug}"
            )
            targets[cid] = (label, unit_url)
    return targets


def resume_target(user, cohort: Cohort) -> tuple[str, str]:
    """The Continue/Start course/Open course label and target (§4)."""

    course_url = cohort_url(cohort)
    if cohort.curriculum_format != CurriculumFormat.MODULES:
        return "Open course", course_url

    next_unit = (
        Unit.objects.filter(module__cohort=cohort)
        .select_related("module")
        .annotate(is_read=Exists(UnitReadState.objects.filter(user=user, unit_id=OuterRef("pk"))))
        .order_by("module__position", "position")
        .filter(is_read=False)
        .first()
    )
    if next_unit is None:
        # Either every unit is read, or the cohort has no units at all.
        return "Open course", course_url

    any_read = UnitReadState.objects.filter(user=user, unit__module__cohort=cohort).exists()
    label = "Continue" if any_read else "Start course"
    unit_url = reverse(
        "cohort_unit",
        kwargs={
            "course_slug": cohort.course.slug,
            "cohort_identifier": cohort.identifier,
            "module_slug": next_unit.module.slug,
            "unit_slug": next_unit.slug,
        },
    )
    return label, unit_url


@dataclass
class CohortCoursework:
    """One active cohort's coursework as the member home reads it: deadlines and progress."""

    deadlines: list[DeadlineItem]
    progress: SubmissionProgress | None


def coursework_for_cohorts(
    user,
    cohorts: list[Cohort],
    now,
    *,
    catalogue: _PublicHomeCatalogue | None = None,
    submitted_hw_ids: set[int] | None = None,
    submitted_project_ids: set[int] | None = None,
    handed_in_project_ids: set[int] | None = None,
) -> dict[int, CohortCoursework]:
    """Every active cohort's actionable deadlines (§4) and submitted-module count.

    Homework and project structure comes from the shared public catalogue; the
    learner's own submission state is supplied by ``_load_learner_activity`` (or
    read in one batched query when called standalone).
    """

    by_id = {cohort.id: cohort for cohort in cohorts}
    if not by_id:
        return {}
    cat = _public_home_catalogue() if catalogue is None else catalogue
    has_hw = any(cat.homeworks_by_cohort.get(cid) for cid in by_id)
    has_proj = any(cat.projects_by_cohort.get(cid) for cid in by_id)

    if submitted_hw_ids is None or submitted_project_ids is None or handed_in_project_ids is None:
        activity = _load_learner_activity(
            user,
            need_hw=has_hw and submitted_hw_ids is None,
            need_proj=has_proj and (submitted_project_ids is None or handed_in_project_ids is None),
            need_units=False,
            need_lessons=False,
            need_slack=False,
        )
        hw_done = activity.submitted_hw_ids if submitted_hw_ids is None else submitted_hw_ids
        proj_done = (
            activity.submitted_project_ids
            if submitted_project_ids is None
            else submitted_project_ids
        )
        proj_handed_in = (
            activity.handed_in_project_ids
            if handed_in_project_ids is None
            else handed_in_project_ids
        )
    else:
        hw_done = submitted_hw_ids
        proj_done = submitted_project_ids
        proj_handed_in = handed_in_project_ids

    totals = dict.fromkeys(by_id, 0)
    submitted = dict.fromkeys(by_id, 0)
    deadlines: dict[int, list[DeadlineItem]] = {cohort_id: [] for cohort_id in by_id}
    url_kwargs = {cohort_id: canonical_cohort_url_kwargs(c) for cohort_id, c in by_id.items()}

    for cohort_id, cohort in by_id.items():
        for homework in cat.homeworks_by_cohort.get(cohort_id, ()):
            totals[cohort_id] += 1
            if homework.id in hw_done:
                submitted[cohort_id] += 1
            elif homework.state == HomeworkState.OPEN.value and homework.due_date >= now:
                deadlines[cohort_id].append(
                    DeadlineItem(
                        due=homework.due_date,
                        title=homework.title,
                        url=reverse(
                            "cohort_homework",
                            kwargs={**url_kwargs[cohort_id], "homework_slug": homework.slug},
                        ),
                        cohort_title=cohort.title,
                    )
                )

        for project in cat.projects_by_cohort.get(cohort_id, ()):
            totals[cohort_id] += 1
            if project.id in proj_done:
                submitted[cohort_id] += 1
            kwargs = {**url_kwargs[cohort_id], "project_slug": project.slug}
            if (
                project.state == ProjectState.COLLECTING_SUBMISSIONS.value
                and project.submission_due_date >= now
                and project.id not in proj_handed_in
            ):
                deadlines[cohort_id].append(
                    DeadlineItem(
                        due=project.submission_due_date,
                        title=project.title,
                        url=reverse("cohort_project", kwargs=kwargs),
                        cohort_title=cohort.title,
                    )
                )
            elif (
                project.state == ProjectState.PEER_REVIEWING.value
                and project.peer_review_due_date >= now
            ):
                deadlines[cohort_id].append(
                    DeadlineItem(
                        due=project.peer_review_due_date,
                        title=project.title,
                        url=reverse("cohort_projects_eval", kwargs=kwargs),
                        cohort_title=cohort.title,
                    )
                )

    result: dict[int, CohortCoursework] = {}
    for cohort_id in by_id:
        items = sorted(deadlines[cohort_id], key=lambda item: item.due)
        total = totals[cohort_id]
        progress = (
            SubmissionProgress(
                submitted=submitted[cohort_id],
                total=total,
                percent=round(submitted[cohort_id] * 100 / total),
            )
            if total
            else None
        )
        result[cohort_id] = CohortCoursework(deadlines=items, progress=progress)
    return result


def _next_edition_campaigns(
    finished_cohorts: list[Cohort],
    catalogue: _PublicHomeCatalogue,
) -> dict[int, RegistrationCampaign]:
    """Resolve ``next_edition_campaigns_for_cohorts`` in memory from ``catalogue``."""

    if not finished_cohorts:
        return {}
    result: dict[int, RegistrationCampaign] = {}
    for cohort in finished_cohorts:
        slug = campaign_slug_in_registration_url(cohort.registration_url)
        if not slug:
            continue
        campaign = catalogue.active_campaigns_by_slug.get(slug)
        if campaign is not None and campaign.current_course_id != cohort.id:
            result[cohort.id] = campaign
    return result


def _active_cohort_card(
    user,
    cohort: Cohort,
    has_enrollment: bool,
    coursework: CohortCoursework,
    *,
    cta: tuple[str, str] | None = None,
    course_url: str | None = None,
) -> CohortCard:
    cta_label, cta_url = cta if cta is not None else resume_target(user, cohort)
    deadlines = coursework.deadlines
    return CohortCard(
        cohort=cohort,
        course_url=course_url or cohort_url(cohort),
        kind="active",
        progress=coursework.progress if has_enrollment else None,
        next_deadline=deadlines[0] if deadlines else None,
        cta_label=cta_label,
        cta_url=cta_url,
    )


def _upcoming_cohort_card(
    has_enrollment: bool,
    cohort: Cohort,
    *,
    course_url: str | None = None,
) -> CohortCard:
    del has_enrollment
    return CohortCard(
        cohort=cohort,
        course_url=course_url or cohort_url(cohort),
        kind="upcoming",
    )


def _finished_cohort_card(
    cohort: Cohort,
    enrollment: Any | None,
    next_edition_campaign,
    *,
    course_url: str | None = None,
) -> CohortCard:
    total_score = None
    certificate_url = None
    if enrollment is not None and cohort.first_homework_scored:
        total_score = enrollment.total_score
        certificate_url = enrollment.certificate_url
    return CohortCard(
        cohort=cohort,
        course_url=course_url or cohort_url(cohort),
        kind="finished",
        total_score=total_score,
        certificate_url=certificate_url,
        next_edition_campaign=next_edition_campaign,
    )


def _attach_self_paced(
    user,
    active_cards: list[CohortCard],
    finished_cards: list[CohortCard],
    cohorts: list[Cohort],
    *,
    catalogue: _PublicHomeCatalogue | None = None,
    registrations: list[CourseRegistration] | None = None,
    read_lessons_by_module: dict[int, int] | None = None,
) -> None:
    """Self-paced rows and the finished cards' "continue self-paced" offer (2026-12-09)."""

    del cohorts
    from courses.services.self_paced import SelfPacedCard

    cat = _public_home_catalogue() if catalogue is None else catalogue
    paced_cards = [
        card for card in active_cards if card.cohort.delivery_mode == DeliveryMode.SELF_PACED
    ]
    self_paced_families = {card.cohort.course_id for card in paced_cards}

    if paced_cards:
        resolved_regs = viewer_registrations(user) if registrations is None else registrations
        if read_lessons_by_module is None:
            need_lessons = any(
                cat.curriculum_modules_by_family.get(card.cohort.course_id) for card in paced_cards
            )
            lesson_counts = _load_learner_activity(
                user,
                need_hw=False,
                need_proj=False,
                need_units=False,
                need_lessons=need_lessons,
                need_slack=False,
            ).read_lessons_by_module
        else:
            lesson_counts = read_lessons_by_module

        for card in paced_cards:
            family_id = card.cohort.course_id
            modules = (
                cat.curriculum_modules_by_family.get(family_id, ()) if family_id is not None else ()
            )
            done = sum(
                1
                for mod_id, lesson_count in modules
                if lesson_count and lesson_counts.get(mod_id, 0) >= lesson_count
            )
            total = len(modules)
            registration = None
            if family_id is not None:
                for row in resolved_regs:
                    if row.campaign_id is None:
                        continue
                    if cat.campaign_family_ids.get(row.campaign_id) == family_id:
                        registration = row
                        break
            rolled_into = None
            if registration is not None and registration.course_id and registration.rolled_over_at:
                rolled_into = registration.course
            card.self_paced = SelfPacedCard(
                modules_done=done,
                modules_total=total,
                registration_id=registration.pk if registration is not None else None,
                rollover=bool(registration is not None and registration.rollover),
                rolled_into=rolled_into,
            )

    for card in finished_cards:
        if (
            card.next_edition_campaign is not None
            and card.next_edition_campaign.current_course_id is None
            and not card.certificate_url
            and card.cohort.course_id not in self_paced_families
        ):
            card.offers_self_paced = card.cohort.course_id in cat.self_paced_family_ids


@dataclass(frozen=True)
class _PublicDiscoverCandidate:
    """One catalogue family card as every viewer sees it (no viewer state)."""

    family_id: Any
    title: str
    cohort_year: int
    start_date: date | None
    url: str


def _discover_recency_key(cohort: Cohort) -> tuple[int, date, date, int]:
    return (
        cohort.year,
        cohort.start_date or date.min,
        cohort.end_date or date.min,
        cohort.id,
    )


def _discover_candidates_from_catalogue(
    catalogue: _PublicHomeCatalogue,
    today: date,
) -> list[_PublicDiscoverCandidate]:
    """Active, then open-registration family cards, derived in memory from ``catalogue``."""

    cohorts_by_family: dict[Any, list[Cohort]] = defaultdict(list)
    for cohort in catalogue.cohorts:
        if cohort.visible and cohort.course_id is not None and cohort.course.visible:
            cohorts_by_family[cohort.course_id].append(cohort)

    active_candidates: list[_PublicDiscoverCandidate] = []
    open_candidates: list[_PublicDiscoverCandidate] = []
    for family_id, family_cohorts in cohorts_by_family.items():
        active: list[Cohort] = []
        open_reg: list[Cohort] = []
        for cohort in family_cohorts:
            kind = classify_cohort(cohort, today)
            if kind == "active":
                active.append(cohort)
            elif kind == "upcoming":
                open_reg.append(cohort)
        if active:
            rep = max(active, key=_discover_recency_key)
            active_candidates.append(
                _PublicDiscoverCandidate(
                    family_id=family_id,
                    title=rep.course.title,
                    cohort_year=rep.year,
                    start_date=rep.start_date,
                    url=catalogue.cohort_urls.get(rep.id) or cohort_url(rep),
                )
            )
        elif open_reg:
            rep = max(open_reg, key=_discover_recency_key)
            open_candidates.append(
                _PublicDiscoverCandidate(
                    family_id=family_id,
                    title=rep.course.title,
                    cohort_year=rep.year,
                    start_date=rep.start_date,
                    url=catalogue.cohort_urls.get(rep.id) or cohort_url(rep),
                )
            )
    return active_candidates + open_candidates


def discover_cards(
    user,
    exclude_family_ids: set,
    limit: int,
    *,
    catalogue: _PublicHomeCatalogue | None = None,
    today: date | None = None,
) -> list[DiscoverCard]:
    """Catalogue cards for families the user has no cohort in (§5): active first, then open.

    Derived from the shared public ``_PublicHomeCatalogue`` (``prefetch=False``)
    so no hourly keys enter ``/``'s prefetch manifest and no per-cohort count
    subqueries or ``CohortBuildItem`` prefetches run.
    """

    del user
    cat = _public_home_catalogue() if catalogue is None else catalogue
    resolved_today = timezone.localdate() if today is None else today
    candidates = _discover_candidates_from_catalogue(cat, resolved_today)
    results: list[DiscoverCard] = []
    for candidate in candidates:
        if candidate.family_id in exclude_family_ids:
            continue
        if len(results) >= limit:
            break
        start_display = ""
        if candidate.start_date and candidate.start_date > resolved_today:
            start = candidate.start_date
            start_display = f"{start:%B} {start.day}, {start:%Y}"
        results.append(
            DiscoverCard(
                title=candidate.title,
                cohort_label=f"{candidate.cohort_year} cohort",
                start_display=start_display,
                url=candidate.url,
            )
        )
    return results


def upcoming_events(limit: int = EVENTS_CAP):
    now = timezone.now()
    if timezone.is_naive(now):
        now = timezone.make_aware(now)
    return tuple(
        {**event, "home_time": event_time_display(event["starts_at"])}
        for event in upcoming_event_links(now, limit)
    )


@dataclass
class ChecklistItem:
    key: str
    title: str
    description: str
    action_label: str
    action_url: str
    complete: bool
    skip_key: str | None = None


def checklist_items(
    user,
    dismissals: dict,
    *,
    has_cohorts: bool | None = None,
    slack_joined: bool | None = None,
    profile_complete: bool | None = None,
) -> list[ChecklistItem]:
    from courses.views.cohort_setup import has_joined_or_requested_slack, slack_join_url

    course_complete = bool(my_cohorts(user)) if has_cohorts is None else has_cohorts
    # Done when the member is in Slack or has asked to join through the site's
    # join flow -- never on the click of the link (owner 2026-12-09) -- or
    # when they skip it.
    if dismissals.get(CHECKLIST_SKIP_SLACK):
        slack_complete = True
    elif slack_joined is not None:
        slack_complete = slack_joined
    else:
        slack_complete = has_joined_or_requested_slack(user)
    if dismissals.get(CHECKLIST_SKIP_PROFILE):
        resolved_profile_complete = True
    elif profile_complete is not None:
        resolved_profile_complete = profile_complete
    else:
        resolved_profile_complete = profile_is_complete(user)

    # Slack is the last item (owner 2026-12-09).
    items = [
        ChecklistItem(
            key="course",
            title="Pick your first course",
            description=(
                "Free, cohort-based, with homework, projects, and a certificate at the end."
            ),
            action_label="Browse courses",
            action_url=reverse("course_list"),
            complete=course_complete or bool(dismissals.get(CHECKLIST_SKIP_COURSE)),
            skip_key=CHECKLIST_SKIP_COURSE,
        ),
        ChecklistItem(
            key="profile",
            title="Tell us about you",
            description=(
                "Your name, country, and role prefill every course registration. Enter them once."
            ),
            action_label="Add your details",
            action_url=reverse("account_welcome"),
            complete=resolved_profile_complete or bool(dismissals.get(CHECKLIST_SKIP_PROFILE)),
            skip_key=CHECKLIST_SKIP_PROFILE,
        ),
        ChecklistItem(
            key="slack",
            title="Join the DataTalks.Club Slack",
            description="Where course questions get asked and answered.",
            action_label="Join Slack",
            action_url=slack_join_url(),
            complete=slack_complete,
            skip_key=CHECKLIST_SKIP_SLACK,
        ),
    ]
    return items


def _as_unconfirmed_registration(row: Any) -> CourseRegistration:
    if isinstance(row, CourseRegistration):
        return row
    reg = CourseRegistration(
        id=row.id,
        campaign_id=row.campaign_id,
        course_id=row.course_id,
        user_id=row.user_id,
        email_normalized=row.email_normalized,
        email_confirmed=False,
        status=row.status,
        rollover=row.rollover,
        created_at=row.created_at,
        updated_at=row.updated_at,
        rolled_over_at=row.rolled_over_at,
    )
    campaign = row.campaign
    if isinstance(campaign, RegistrationCampaign):
        reg.campaign = campaign
    elif campaign is not None:
        reg.campaign = RegistrationCampaign(
            id=campaign.id,
            slug=campaign.slug,
            title=campaign.title,
        )
    return reg


def _unconfirmed_registrations(
    user,
    *,
    registrations: list[Any] | None = None,
) -> list[CourseRegistration]:
    """The viewer's unconfirmed registrations, newest first.

    Inside a request the viewer's registrations are already loaded once
    (``viewer_registrations``, same owner filter, campaign and course joined),
    so this reads them from there instead of a second registrations query.
    """

    from core.request_cache import current_memo

    if registrations is not None and normalized_user_email(user):
        rows = [
            _as_unconfirmed_registration(row) for row in registrations if not row.email_confirmed
        ]
        rows.sort(key=lambda row: row.created_at, reverse=True)
        return rows
    if current_memo() is not None and normalized_user_email(user):
        rows = [row for row in viewer_registrations(user) if not row.email_confirmed]
        rows.sort(key=lambda row: row.created_at, reverse=True)
        return rows
    return list(
        CourseRegistration.objects.filter(
            Q(user=user) | Q(email_normalized=(user.email or "").strip().lower()),
            email_confirmed=False,
        )
        .select_related("campaign", "course")
        .order_by("-created_at")
    )


def member_home_context(request) -> dict:
    """The signed-in home's context, cached per member in ``member_home_cache``.

    ``courses.services.member_home_cache`` keeps the per-member part and drops
    it on the member's own writes; the upcoming-events strip is public and is
    read fresh (from its shared cache, prefetched in the same ``get_many``) on
    every request.
    """

    from courses.services.member_home_cache import cached_member_home_context

    context = cached_member_home_context(request.user, lambda: _member_context(request))
    context["upcoming_events"] = upcoming_events()
    return context


def build_member_home_context(request) -> dict:
    return {**_member_context(request), "upcoming_events": upcoming_events()}


def _load_member_enrollments_and_registrations(
    user,
    catalogue: _PublicHomeCatalogue,
    *,
    need_enrollments: bool = True,
    need_registrations: bool = True,
    include_activity: bool = False,
    need_slack: bool = False,
    need_profile: bool = False,
) -> tuple[list[Enrollment], list[CourseRegistration], _LearnerActivity | None]:
    """Load a member's enrollments, registrations, and optionally activity in one UNION ALL query.

    Uses ``catalogue`` for ``Cohort`` and ``RegistrationCampaign`` lookup so the
    query needs zero table JOINs and only falls back to DB if an ID is absent
    from the cached catalogue.
    """

    branches: list[Any] = []
    if need_enrollments:
        enroll_branch = (
            Enrollment.objects.filter(student=user)
            .order_by()
            .annotate(
                _kind=Value(1, output_field=IntegerField()),
                _campaign_id=Value(0, output_field=IntegerField()),
                _email_confirmed=Value(False, output_field=BooleanField()),
                _email_normalized=Value("", output_field=CharField()),
                _status=Value("", output_field=CharField()),
                _rollover=Value(False, output_field=BooleanField()),
                _created_at=Value(None, output_field=DateTimeField()),
                _updated_at=Value(None, output_field=DateTimeField()),
                _rolled_over_at=Value(None, output_field=DateTimeField()),
            )
            .values_list(
                "_kind",
                "id",
                "course_id",
                "_campaign_id",
                "_email_confirmed",
                "_email_normalized",
                "_status",
                "total_score",
                "certificate_url",
                "_rollover",
                "_created_at",
                "_updated_at",
                "_rolled_over_at",
            )
        )
        branches.append(enroll_branch)

    if need_registrations:
        email = normalized_user_email(user)
        owner = Q(user=user) | Q(email_normalized=email) if email else Q(user=user)
        reg_branch = (
            CourseRegistration.objects.filter(owner)
            .order_by()
            .annotate(
                _kind=Value(2, output_field=IntegerField()),
                _course_id=Coalesce("course_id", Value(0), output_field=IntegerField()),
                _total_score=Value(0, output_field=IntegerField()),
                _certificate_url=Value("", output_field=CharField()),
            )
            .values_list(
                "_kind",
                "id",
                "_course_id",
                "campaign_id",
                "email_confirmed",
                "email_normalized",
                "status",
                "_total_score",
                "_certificate_url",
                "rollover",
                "created_at",
                "updated_at",
                "rolled_over_at",
            )
        )
        branches.append(reg_branch)

    submitted_hw_ids: set[int] = set()
    submitted_project_ids: set[int] = set()
    handed_in_project_ids: set[int] = set()
    read_unit_ids: set[int] = set()
    read_lessons_by_module: dict[int, int] = {}
    slack_joined: bool | None = None
    profile_complete: bool | None = None

    if include_activity:
        extra_branches, slack_joined, profile_complete = _activity_branches(
            user,
            need_hw=True,
            need_proj=True,
            need_units=True,
            need_lessons=True,
            need_slack=need_slack,
            need_profile=need_profile,
            padded=True,
        )
        branches.extend(extra_branches)

    enrollments: list[Any] = []
    registrations: list[Any] = []
    missing_cohort_ids: set[int] = set()
    missing_campaign_ids: set[int] = set()

    rows: Any = ()
    if len(branches) == 1:
        rows = branches[0]
    elif branches:
        rows = branches[0].union(*branches[1:], all=True)
    for (
        kind,
        row_id,
        course_id,
        campaign_id,
        email_confirmed,
        email_normalized,
        status,
        total_score,
        certificate_url,
        rollover,
        created_at,
        updated_at,
        rolled_over_at,
    ) in rows:
        if kind == 1:
            cohort = catalogue.cohorts_by_id.get(course_id)
            if cohort is None:
                missing_cohort_ids.add(course_id)
            enrollments.append(
                _MemberEnrollment(
                    id=row_id,
                    pk=row_id,
                    student_id=user.pk,
                    course_id=course_id,
                    course=cohort,
                    total_score=total_score,
                    certificate_url=certificate_url or "",
                )
            )
        elif kind == 2:
            cid = course_id or None
            campaign = catalogue.campaigns_by_id.get(campaign_id)
            if campaign is None:
                missing_campaign_ids.add(campaign_id)
            cohort = None
            if cid is not None:
                cohort = catalogue.cohorts_by_id.get(cid)
                if cohort is None:
                    missing_cohort_ids.add(cid)
            registrations.append(
                _MemberRegistration(
                    id=row_id,
                    pk=row_id,
                    campaign_id=campaign_id,
                    campaign=campaign,
                    course_id=cid,
                    course=cohort,
                    user_id=user.pk,
                    email_normalized=email_normalized or "",
                    email_confirmed=bool(email_confirmed),
                    status=status,
                    rollover=bool(rollover),
                    created_at=created_at,
                    updated_at=updated_at,
                    rolled_over_at=rolled_over_at,
                )
            )
        elif kind == 3:
            submitted_hw_ids.add(int(row_id))
        elif kind == 4:
            pid = int(row_id)
            submitted_project_ids.add(pid)
            if total_score:
                handed_in_project_ids.add(pid)
        elif kind == 5:
            read_unit_ids.add(int(row_id))
        elif kind == 6:
            mid = int(row_id)
            read_lessons_by_module[mid] = read_lessons_by_module.get(mid, 0) + 1
        elif kind == 7:
            slack_joined = True
        elif kind == 8:
            profile_complete = True

    if missing_cohort_ids:
        extra_cohorts = {
            c.id: c
            for c in Cohort.objects.filter(id__in=missing_cohort_ids).select_related("course")
        }
        for e in enrollments:
            if e.course_id in extra_cohorts:
                e.course = extra_cohorts[e.course_id]
        for r in registrations:
            if r.course_id and r.course_id in extra_cohorts:
                r.course = extra_cohorts[r.course_id]
    if missing_campaign_ids:
        extra_campaigns = {
            c.id: c for c in RegistrationCampaign.objects.filter(id__in=missing_campaign_ids)
        }
        for r in registrations:
            if r.campaign_id in extra_campaigns:
                r.campaign = extra_campaigns[r.campaign_id]

    enrollments.sort(key=lambda e: (-e.course.year, -e.course_id))
    registrations.sort(
        key=lambda r: (
            -(r.updated_at.timestamp() if r.updated_at is not None else 0.0),
            -r.pk,
        )
    )
    activity = (
        _LearnerActivity(
            submitted_hw_ids=submitted_hw_ids,
            submitted_project_ids=submitted_project_ids,
            handed_in_project_ids=handed_in_project_ids,
            read_unit_ids=read_unit_ids,
            read_lessons_by_module=read_lessons_by_module,
            slack_joined=slack_joined,
            profile_complete=profile_complete,
        )
        if include_activity
        else None
    )
    return enrollments, registrations, activity


def _member_context(request) -> dict:
    from core.request_cache import current_memo

    user = request.user
    now = timezone.now()
    today = timezone.localdate(now)
    dismissals = user.home_dismissals or {}
    memo = current_memo()

    catalogue = _public_home_catalogue()
    warm_state = _warm_learner_state_if_cached(user) if memo is not None else None
    need_slack = not bool(dismissals.get(CHECKLIST_SKIP_SLACK))
    need_profile = not bool(dismissals.get(CHECKLIST_SKIP_PROFILE))

    registrations: list[CourseRegistration] | None = None
    activity: _LearnerActivity | None = None
    if memo is not None:
        need_enrollments = not (
            warm_state is not None
            and all(es.course_id in catalogue.cohorts_by_id for es in warm_state.enrollments)
        )
        need_registrations = not (warm_state is not None and not warm_state.registrations)
        if need_enrollments or need_registrations:
            loaded_enrollments, registrations, activity = (
                _load_member_enrollments_and_registrations(
                    user,
                    catalogue,
                    need_enrollments=need_enrollments,
                    need_registrations=need_registrations,
                    include_activity=warm_state is None,
                    need_slack=need_slack,
                    need_profile=need_profile,
                )
            )
            enrollments_list = (
                loaded_enrollments if need_enrollments else list(warm_state.enrollments)
            )
        else:
            enrollments_list = list(warm_state.enrollments)
            registrations = []
        cohorts = _my_cohorts_from_viewer(
            user,
            catalogue=catalogue,
            enrollments_list=enrollments_list,
            registrations=registrations,
        )
        memo[f"courses.member_home.cohorts:{user.pk}"] = cohorts
        cohort_id_set = {c.id for c in cohorts}
        enrollments: dict[int, Any] = {
            enrollment.course_id: enrollment
            for enrollment in enrollments_list
            if enrollment.course_id in cohort_id_set
        }
    else:
        cohorts = my_cohorts(user)
        enrollments = {
            enrollment.course_id: enrollment
            for enrollment in Enrollment.objects.filter(student=user, course__in=cohorts)
        }

    states = {cohort.id: classify_cohort(cohort, today) for cohort in cohorts}
    active_cohorts = [cohort for cohort in cohorts if states[cohort.id] == "active"]
    finished_cohorts = [cohort for cohort in cohorts if states[cohort.id] == "finished"]

    if activity is None:
        need_hw = any(catalogue.homeworks_by_cohort.get(c.id) for c in active_cohorts)
        need_proj = any(catalogue.projects_by_cohort.get(c.id) for c in active_cohorts)
        need_units = any(
            c.curriculum_format == CurriculumFormat.MODULES and catalogue.units_by_cohort.get(c.id)
            for c in active_cohorts
        )
        need_lessons = any(
            c.delivery_mode == DeliveryMode.SELF_PACED
            and catalogue.curriculum_modules_by_family.get(c.course_id)
            for c in active_cohorts
        )

        activity = _load_learner_activity(
            user,
            need_hw=need_hw,
            need_proj=need_proj,
            need_units=need_units,
            need_lessons=need_lessons,
            need_slack=need_slack,
            need_profile=need_profile,
            warm_state=warm_state,
        )

    coursework = coursework_for_cohorts(
        user,
        active_cohorts,
        now,
        catalogue=catalogue,
        submitted_hw_ids=activity.submitted_hw_ids,
        submitted_project_ids=activity.submitted_project_ids,
        handed_in_project_ids=activity.handed_in_project_ids,
    )
    campaigns = _next_edition_campaigns(finished_cohorts, catalogue)
    resume_targets = resume_targets_for_cohorts(
        user,
        active_cohorts,
        catalogue=catalogue,
        read_unit_ids=activity.read_unit_ids,
    )

    active_cards: list[CohortCard] = []
    upcoming_cards: list[CohortCard] = []
    finished_cards: list[CohortCard] = []
    for cohort in cohorts:
        enrollment = enrollments.get(cohort.id)
        state = states[cohort.id]
        c_url = catalogue.cohort_urls.get(cohort.id) or cohort_url(cohort)
        if state == "active":
            active_cards.append(
                _active_cohort_card(
                    user,
                    cohort,
                    enrollment is not None,
                    coursework[cohort.id],
                    cta=resume_targets.get(cohort.id),
                    course_url=c_url,
                )
            )
        elif state == "upcoming":
            upcoming_cards.append(
                _upcoming_cohort_card(enrollment is not None, cohort, course_url=c_url)
            )
        else:
            finished_cards.append(
                _finished_cohort_card(
                    cohort,
                    enrollment,
                    campaigns.get(cohort.id),
                    course_url=c_url,
                )
            )

    # Newest first, matching the cohort page's own recency ordering.
    finished_cards.sort(key=lambda card: card.cohort.year, reverse=True)
    _attach_self_paced(
        user,
        active_cards,
        finished_cards,
        cohorts,
        catalogue=catalogue,
        registrations=registrations,
        read_lessons_by_module=activity.read_lessons_by_module,
    )

    due_soon: list[DeadlineItem] = []
    if len(active_cards) >= 2:
        window_end = now + timedelta(days=DUE_SOON_WINDOW_DAYS)
        for card in active_cards:
            for item in coursework[card.cohort.id].deadlines:
                if item.due <= window_end:
                    due_soon.append(item)
        due_soon.sort(key=lambda item: item.due)
        due_soon = due_soon[:DUE_SOON_CAP]

    applications = course_applications(
        user,
        set(enrollments),
        registrations=registrations,
        catalogue=catalogue,
    )
    if cohorts or applications:
        state = "state_2" if active_cards or upcoming_cards or applications else "state_3"
    else:
        state = "state_1"

    family_ids = {cohort.course_id for cohort in cohorts}
    # A course the member has applied to is not one to discover again.
    family_ids |= {a.family_id for a in applications if a.family_id is not None}
    discover_limit = DISCOVER_CAP_STATE_1 if state == "state_1" else DISCOVER_CAP_OTHER_STATES
    discover = discover_cards(
        user,
        family_ids,
        discover_limit,
        catalogue=catalogue,
        today=today,
    )

    # An application counts as having picked a course for the checklist.
    checklist = checklist_items(
        user,
        dismissals,
        has_cohorts=bool(cohorts or applications),
        slack_joined=activity.slack_joined,
        profile_complete=activity.profile_complete,
    )
    checklist_complete = all(item.complete for item in checklist)
    checklist_dismissed = bool(dismissals.get(CHECKLIST_DISMISSED))

    unconfirmed_registrations = _unconfirmed_registrations(user, registrations=registrations)

    return {
        "member_home_state": state,
        "active_cards": active_cards,
        "upcoming_cards": upcoming_cards,
        "finished_cards": finished_cards,
        "your_courses_cards": active_cards + upcoming_cards,
        "course_applications": applications,
        "due_soon": due_soon,
        "show_due_soon": len(active_cards) >= 2,
        # A course row that prints a "Next deadline" needs the timezone named
        # once under the list, unless the "Due soon" section already says it.
        "course_deadline_note": any(
            card.next_deadline and not card.self_paced for card in active_cards
        ),
        "discover_cards": discover,
        "discover_heading": (
            "Courses you can join today" if state == "state_1" else "More free courses"
        ),
        "checklist_items": checklist,
        "checklist_complete": checklist_complete,
        "checklist_dismissed": checklist_dismissed,
        "checklist_done_count": sum(1 for item in checklist if item.complete),
        "unconfirmed_registrations": unconfirmed_registrations,
    }
