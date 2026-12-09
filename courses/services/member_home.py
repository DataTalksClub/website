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

from dataclasses import dataclass
from datetime import date, timedelta

from django.db.models import Exists, OuterRef, Q
from django.urls import reverse
from django.utils import timezone

from accounts.home_dismissals import (
    CHECKLIST_DISMISSED,
    CHECKLIST_SKIP_COURSE,
    CHECKLIST_SKIP_PROFILE,
    CHECKLIST_SKIP_SLACK,
    HOME_DISMISSAL_KEYS,
)
from content.event_content import upcoming_events as next_upcoming_events
from core.home_content import event_time_display
from core.shared_public_cache import shared_public_value
from course_management.mail_payloads import normalized_user_email
from courses.course_page_content import SubmissionProgress
from courses.models.cohort import Cohort, CourseRegistration, CurriculumFormat, Enrollment
from courses.models.curriculum import Unit, UnitReadState
from courses.models.homework import Homework, HomeworkState, Submission
from courses.models.project import Project, ProjectState, ProjectSubmission
from courses.registration_wall import application_status
from courses.services.course_catalog_cards import course_family_cards
from courses.services.invite_links import invite_links_for_families
from courses.services.registration_campaigns import next_edition_campaigns_for_cohorts
from courses.services.viewer_state import viewer_enrollments, viewer_registrations
from courses.views.course_list import prepare_course_list_courses
from courses.views.url_utils import canonical_cohort_url_kwargs, cohort_url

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
    invite_link: object | None = None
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
    family_id: int | None = None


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


def course_applications(user, enrolled_cohort_ids: set[int]) -> list[CourseApplication]:
    """The member's open applications, newest first, for the "Your courses" block.

    An unconfirmed row waits in the confirm-your-email block instead.  A stale
    row is dropped: one for a finished cohort, or an unbound one whose campaign
    has closed.  An enrollment in the row's cohort makes it a course, not an
    application.
    """

    applications: list[CourseApplication] = []
    for row in viewer_registrations(user):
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
                else cohort_url(cohort)
            )
        else:
            if not row.campaign.is_active:
                continue
            title = row.campaign.title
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

    from core.request_cache import current_memo

    if current_memo() is not None:
        enrollments_list = viewer_enrollments(user)
        by_id: dict[int, Cohort] = {e.course_id: e.course for e in enrollments_list}
        missing_ids = {
            r.course_id
            for r in viewer_registrations(user)
            if r.course_id and r.course_id not in by_id and not is_open_application(r)
        }
        if missing_ids:
            # Cohort and family rows are public; only which ids to ask for is
            # the viewer's, and the key carries nothing but those ids.
            wanted = tuple(sorted(missing_ids))
            for cohort in shared_public_value(
                "member-home-cohorts",
                lambda: list(Cohort.objects.filter(id__in=wanted).select_related("course")),
                parts=wanted,
            ):
                by_id[cohort.id] = cohort
        else:
            # Ensure ``cohort.course`` is available without lazy queries.
            missing_family_ids = [c.id for c in by_id.values() if not c.course_id]
            if missing_family_ids:
                for cohort in Cohort.objects.filter(id__in=missing_family_ids).select_related(
                    "course"
                ):
                    by_id[cohort.id] = cohort
        return list(by_id.values())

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


def resume_targets_for_cohorts(user, cohorts: list[Cohort]) -> dict[int, tuple[str, str]]:
    """Batch ``resume_target`` across ``cohorts`` in at most two queries."""

    targets: dict[int, tuple[str, str]] = {}
    module_cohorts = [c for c in cohorts if c.curriculum_format == CurriculumFormat.MODULES]
    for cohort in cohorts:
        if cohort.curriculum_format != CurriculumFormat.MODULES:
            targets[cohort.id] = ("Open course", cohort_url(cohort))
    if not module_cohorts:
        return targets

    cohort_by_id = {c.id: c for c in module_cohorts}
    next_unit_by_cohort: dict[int, Unit] = {}
    unread_units = (
        Unit.objects.filter(module__cohort_id__in=cohort_by_id)
        .select_related("module")
        .annotate(is_read=Exists(UnitReadState.objects.filter(user=user, unit_id=OuterRef("pk"))))
        .filter(is_read=False)
        .order_by("module__cohort_id", "module__position", "position")
    )
    for unit in unread_units:
        cid = unit.module.cohort_id
        if cid not in next_unit_by_cohort:
            next_unit_by_cohort[cid] = unit

    read_cohort_ids: set[int] = set()
    if next_unit_by_cohort:
        read_cohort_ids = set(
            UnitReadState.objects.filter(user=user, unit__module__cohort_id__in=next_unit_by_cohort)
            .values_list("unit__module__cohort_id", flat=True)
            .distinct()
        )

    for cid, cohort in cohort_by_id.items():
        next_unit = next_unit_by_cohort.get(cid)
        if next_unit is None:
            targets[cid] = ("Open course", cohort_url(cohort))
        else:
            label = "Continue" if cid in read_cohort_ids else "Start course"
            unit_url = reverse(
                "cohort_unit",
                kwargs={
                    "course_slug": cohort.course.slug,
                    "cohort_identifier": cohort.identifier,
                    "module_slug": next_unit.module.slug,
                    "unit_slug": next_unit.slug,
                },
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


def coursework_for_cohorts(user, cohorts: list[Cohort], now) -> dict[int, CohortCoursework]:
    """Every active cohort's actionable deadlines (§4) and submitted-module count, in two queries.

    The deadlines are state-filtered like the reminders
    (``courses/deadline_reminder_queries.py``): open homework not yet
    submitted, projects collecting submissions the learner has not handed in
    (a volunteer-review-only entry is not a submission), and projects in peer
    review.  The progress is the cohort page's own count
    (``courses.course_page_content.submission_progress``): every homework and
    project is a module, submitted when the learner has any submission for it.

    One homework query and one project query cover every cohort, with the
    learner's submissions as ``Exists`` annotations, so the page costs the same
    however many cohorts, homeworks and projects the member has.
    """

    by_id = {cohort.id: cohort for cohort in cohorts}
    totals = dict.fromkeys(by_id, 0)
    submitted = dict.fromkeys(by_id, 0)
    deadlines: dict[int, list[DeadlineItem]] = {cohort_id: [] for cohort_id in by_id}
    if not by_id:
        return {}
    url_kwargs = {cohort_id: canonical_cohort_url_kwargs(c) for cohort_id, c in by_id.items()}

    homeworks = (
        Homework.objects.filter(course_id__in=by_id)
        .annotate(
            learner_submitted=Exists(
                Submission.objects.filter(student=user, homework_id=OuterRef("pk"))
            )
        )
        .only("id", "course_id", "slug", "title", "state", "due_date")
        .order_by("due_date", "id")
    )
    for homework in homeworks:
        cohort_id = homework.course_id
        totals[cohort_id] += 1
        if homework.learner_submitted:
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
                    cohort_title=by_id[cohort_id].title,
                )
            )

    learner_submissions = ProjectSubmission.objects.filter(student=user, project_id=OuterRef("pk"))
    projects = (
        Project.objects.filter(course_id__in=by_id)
        .annotate(
            learner_submitted=Exists(learner_submissions),
            learner_handed_in=Exists(learner_submissions.filter(volunteer_review_only=False)),
        )
        .only(
            "id",
            "course_id",
            "slug",
            "title",
            "state",
            "submission_due_date",
            "peer_review_due_date",
        )
        .order_by("id")
    )
    for project in projects:
        cohort_id = project.course_id
        totals[cohort_id] += 1
        if project.learner_submitted:
            submitted[cohort_id] += 1
        kwargs = {**url_kwargs[cohort_id], "project_slug": project.slug}
        if (
            project.state == ProjectState.COLLECTING_SUBMISSIONS.value
            and project.submission_due_date >= now
            and not project.learner_handed_in
        ):
            deadlines[cohort_id].append(
                DeadlineItem(
                    due=project.submission_due_date,
                    title=project.title,
                    url=reverse("cohort_project", kwargs=kwargs),
                    cohort_title=by_id[cohort_id].title,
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
                    cohort_title=by_id[cohort_id].title,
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


def _active_cohort_card(
    user,
    cohort: Cohort,
    has_enrollment: bool,
    coursework: CohortCoursework,
    *,
    cta: tuple[str, str] | None = None,
) -> CohortCard:
    cta_label, cta_url = cta if cta is not None else resume_target(user, cohort)
    deadlines = coursework.deadlines
    return CohortCard(
        cohort=cohort,
        course_url=cohort_url(cohort),
        kind="active",
        progress=coursework.progress if has_enrollment else None,
        next_deadline=deadlines[0] if deadlines else None,
        cta_label=cta_label,
        cta_url=cta_url,
    )


def _upcoming_cohort_card(has_enrollment: bool, cohort: Cohort) -> CohortCard:
    return CohortCard(
        cohort=cohort,
        course_url=cohort_url(cohort),
        kind="upcoming",
    )


def _finished_cohort_card(
    cohort: Cohort, enrollment: Enrollment | None, next_edition_campaign
) -> CohortCard:
    total_score = None
    certificate_url = None
    if enrollment is not None and cohort.first_homework_scored:
        total_score = enrollment.total_score
        certificate_url = enrollment.certificate_url
    return CohortCard(
        cohort=cohort,
        course_url=cohort_url(cohort),
        kind="finished",
        total_score=total_score,
        certificate_url=certificate_url,
        next_edition_campaign=next_edition_campaign,
    )


def _attach_self_paced(user, active_cards, finished_cards, cohorts) -> None:
    """Self-paced rows and the finished cards' "continue self-paced" offer (2026-12-09)."""

    from courses.models.cohort import DeliveryMode
    from courses.services import self_paced

    self_paced_families = set()
    for card in active_cards:
        if card.cohort.delivery_mode == DeliveryMode.SELF_PACED:
            card.self_paced = self_paced.self_paced_card(user, card.cohort)
            self_paced_families.add(card.cohort.course_id)
    candidates = [
        card
        for card in finished_cards
        if card.next_edition_campaign is not None
        and card.next_edition_campaign.current_course_id is None
        and not card.certificate_url
        and card.cohort.course_id not in self_paced_families
    ]
    if not candidates:
        return
    # One read for every candidate family, whatever the member holds.
    offering = self_paced.families_with_self_paced_cohort(
        {card.cohort.course_id for card in candidates}
    )
    for card in candidates:
        card.offers_self_paced = card.cohort.course_id in offering


@dataclass(frozen=True)
class _PublicDiscoverCandidate:
    """One catalogue family card as every viewer sees it (no viewer state)."""

    family_id: int
    title: str
    cohort_year: int
    start_date: date | None
    url: str


def _public_discover_candidates() -> tuple[_PublicDiscoverCandidate, ...]:
    """Active, then open-registration family cards, identical for every viewer."""

    course_groups = prepare_course_list_courses(
        None,
        prefetch_assignments=False,
        include_user_state=False,
    )
    cards = course_family_cards(course_groups)
    ordered = [card for card in cards if card.status in ("active", "open_registration")]
    ordered.sort(key=lambda card: 0 if card.status == "active" else 1)
    return tuple(
        _PublicDiscoverCandidate(
            family_id=card.family.id,
            title=card.title,
            cohort_year=card.cohort.year,
            start_date=card.cohort.start_date,
            url=cohort_url(card.cohort),
        )
        for card in ordered
    )


def discover_cards(user, exclude_family_ids: set, limit: int) -> list[DiscoverCard]:
    """Catalogue cards for families the user has no cohort in (§5): active first, then open.

    The catalogue itself is public, so it comes from the shared cache (one
    entry per page-cache generation and hour, because a cohort's status moves
    with the clock); only the viewer's own families are filtered out here.
    """

    del user
    candidates = shared_public_value(
        "member-home-discover",
        _public_discover_candidates,
        bucket=timezone.now().strftime("%Y-%m-%dT%H"),
    )
    today = timezone.localdate()
    results: list[DiscoverCard] = []
    for candidate in candidates:
        if candidate.family_id in exclude_family_ids:
            continue
        if len(results) >= limit:
            break
        start_display = ""
        if candidate.start_date and candidate.start_date > today:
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
    return tuple(
        {**event, "home_time": event_time_display(event["starts_at"])}
        for event in next_upcoming_events(limit)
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
) -> list[ChecklistItem]:
    from courses.views.cohort_setup import has_joined_or_requested_slack, slack_join_url

    course_complete = bool(my_cohorts(user)) if has_cohorts is None else has_cohorts
    # Done when the member is in Slack or has asked to join through the site's
    # join flow -- never on the click of the link (owner 2026-12-09) -- or
    # when they skip it.
    slack_complete = bool(dismissals.get(CHECKLIST_SKIP_SLACK)) or has_joined_or_requested_slack(
        user
    )
    profile_complete = profile_is_complete(user)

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
            complete=profile_complete or bool(dismissals.get(CHECKLIST_SKIP_PROFILE)),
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


def _unconfirmed_registrations(user) -> list[CourseRegistration]:
    """The viewer's unconfirmed registrations, newest first.

    Inside a request the viewer's registrations are already loaded once
    (``viewer_registrations``, same owner filter, campaign and course joined),
    so this reads them from there instead of a second registrations query.
    """

    from core.request_cache import current_memo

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
    """The signed-in home's context, the member's own part cached for ~45 s.

    ``courses.services.member_home_cache`` keeps the per-member part and drops
    it on the member's own writes; the upcoming-events strip is public and is
    read fresh (from its shared cache) on every request.
    """

    from courses.services.member_home_cache import cached_member_home_context

    context = cached_member_home_context(request.user, lambda: _member_context(request))
    context["upcoming_events"] = upcoming_events()
    return context


def build_member_home_context(request) -> dict:
    return {**_member_context(request), "upcoming_events": upcoming_events()}


def _member_context(request) -> dict:
    user = request.user
    now = timezone.now()
    today = timezone.localdate(now)
    dismissals = user.home_dismissals or {}

    cohorts = my_cohorts(user)
    from core.request_cache import current_memo

    if current_memo() is not None:
        cohort_id_set = {c.id for c in cohorts}
        enrollments = {
            enrollment.course_id: enrollment
            for enrollment in viewer_enrollments(user)
            if enrollment.course_id in cohort_id_set
        }
    else:
        enrollments = {
            enrollment.course_id: enrollment
            for enrollment in Enrollment.objects.filter(student=user, course__in=cohorts)
        }

    states = {cohort.id: classify_cohort(cohort, today) for cohort in cohorts}
    active_cohorts = [cohort for cohort in cohorts if states[cohort.id] == "active"]
    finished_cohorts = [cohort for cohort in cohorts if states[cohort.id] == "finished"]
    coursework = coursework_for_cohorts(user, active_cohorts, now)
    # Which campaign promotes a finished edition's successor is public, keyed
    # by the edition ids alone.
    campaigns = shared_public_value(
        "member-home-next-edition-campaigns",
        lambda: next_edition_campaigns_for_cohorts(finished_cohorts),
        parts=tuple(sorted(cohort.id for cohort in finished_cohorts)),
    )
    resume_targets = resume_targets_for_cohorts(user, active_cohorts)

    active_cards: list[CohortCard] = []
    upcoming_cards: list[CohortCard] = []
    finished_cards: list[CohortCard] = []
    for cohort in cohorts:
        enrollment = enrollments.get(cohort.id)
        state = states[cohort.id]
        if state == "active":
            active_cards.append(
                _active_cohort_card(
                    user,
                    cohort,
                    enrollment is not None,
                    coursework[cohort.id],
                    cta=resume_targets.get(cohort.id),
                )
            )
        elif state == "upcoming":
            upcoming_cards.append(_upcoming_cohort_card(enrollment is not None, cohort))
        else:
            finished_cards.append(
                _finished_cohort_card(cohort, enrollment, campaigns.get(cohort.id))
            )

    # One quiet invite line per course the member is in now or about to start
    # (courses/services/invite_links.py), read for every listed course at once.
    cohorts_by_family: dict = {}
    for cohort in cohorts:
        if cohort.visible:
            cohorts_by_family.setdefault(cohort.course_id, []).append(cohort)
    invite_links = invite_links_for_families(
        user,
        [card.cohort.course for card in active_cards + upcoming_cards],
        cohorts_by_family=cohorts_by_family if cohorts_by_family else None,
    )
    for card in active_cards + upcoming_cards:
        # A course listed twice (a running and an upcoming edition) gets one line.
        card.invite_link = invite_links.pop(card.cohort.course_id, None)

    # Newest first, matching the cohort page's own recency ordering.
    finished_cards.sort(key=lambda card: card.cohort.year, reverse=True)
    _attach_self_paced(user, active_cards, finished_cards, cohorts)

    due_soon: list[DeadlineItem] = []
    if len(active_cards) >= 2:
        window_end = now + timedelta(days=DUE_SOON_WINDOW_DAYS)
        for card in active_cards:
            for item in coursework[card.cohort.id].deadlines:
                if item.due <= window_end:
                    due_soon.append(item)
        due_soon.sort(key=lambda item: item.due)
        due_soon = due_soon[:DUE_SOON_CAP]

    applications = course_applications(user, set(enrollments))
    if cohorts or applications:
        state = "state_2" if active_cards or upcoming_cards or applications else "state_3"
    else:
        state = "state_1"

    family_ids = {cohort.course_id for cohort in cohorts}
    # A course the member has applied to is not one to discover again.
    family_ids |= {a.family_id for a in applications if a.family_id is not None}
    discover_limit = DISCOVER_CAP_STATE_1 if state == "state_1" else DISCOVER_CAP_OTHER_STATES
    discover = discover_cards(user, family_ids, discover_limit)

    # An application counts as having picked a course for the checklist.
    checklist = checklist_items(user, dismissals, has_cohorts=bool(cohorts or applications))
    checklist_complete = all(item.complete for item in checklist)
    checklist_dismissed = bool(dismissals.get(CHECKLIST_DISMISSED))

    unconfirmed_registrations = _unconfirmed_registrations(user)

    return {
        "member_home_state": state,
        "active_cards": active_cards,
        "upcoming_cards": upcoming_cards,
        "finished_cards": finished_cards,
        "your_courses_cards": active_cards + upcoming_cards,
        "course_applications": applications,
        "due_soon": due_soon,
        "show_due_soon": len(active_cards) >= 2,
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
