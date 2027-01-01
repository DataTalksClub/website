import dataclasses
import logging
import random
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.http import Http404
from django.template.loader import render_to_string
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.html import strip_tags
from django.utils.text import Truncator

from content.docs_reader import docs_children, docs_page
from content.faq_data import faq_course_for_family_slug, rendered_faq_preview_questions
from content.social_images.subjects import course_card_from_course, og_image_url
from core.page_cache import (
    CONTENT_FAMILY,
    COUNT_FRESHNESS_SECONDS,
    COURSE_CATALOGUE_FAMILY,
    COURSES_FAMILY,
    KNOWLEDGE_BASE_FAMILY,
    PROJECT_GALLERY_FAMILY,
)
from core.runtime_config import get_str_setting
from core.ttl_cache import SharedTTLCache
from courses.course_page_content import (
    CourseHero,
    ProgramUnit,
    authored_syllabus_rows,
    cohort_homework_schedule_rows,
    cohort_module_schedule_rows,
    cohort_project_schedule_rows,
    course_modules,
    course_state_parts,
    family_course_facts,
    family_course_sections,
    family_edition_rows,
    family_outcome_stats,
    family_project_cards,
    family_registration_specs,
    family_story_rows,
    family_syllabus_rows,
    merge_syllabus_rows_with_projects,
    module_teaching_spans,
    split_current_edition,
    submission_progress,
)
from courses.course_state import (
    FamilyCourseState,
    cohort_facts_line,
    cohort_last_deadlines,
    family_course_state,
    family_heading,
    family_seo_title,
    hero_meta_line,
    live_cohort_is_running,
)
from courses.models.cohort import (
    Cohort,
    Course,
    CourseRegistration,
    CurriculumFormat,
    DeliveryMode,
    Enrollment,
    RegistrationCampaign,
)
from courses.models.homework import HomeworkState, Question
from courses.models.project import Project, ProjectState, ProjectSubmission
from courses.models.project_repo_enrichment import ProjectRepoEnrichment
from courses.models.shared_curriculum import CohortSharedModule, SharedModule
from courses.models.testimonial import TestimonialPlacement
from courses.registration_questions import campaign_asks_application
from courses.registration_wall import application_status, registration_wall_context
from courses.services.attempt_flow import has_projects_section
from courses.services.curriculum_flow import ModuleFlowItem, build_curriculum_flow
from courses.services.invite_links import invite_link_for_family
from courses.services.module_numbering import module_number
from courses.services.project_gallery_links import project_key
from courses.services.registration_campaigns import (
    FamilyRegistration,
    active_campaign_for_cohort,
    family_registration,
    next_edition_campaign_for_cohort,
)
from courses.services.registration_counts import (
    public_course_and_family_registration_counts,
    public_course_registration_count,
)
from courses.services.self_paced import INTENT_NOTIFY, INTENT_SELF_PACED, offers_next_cohort_choice
from courses.views.cohort_setup import cohort_setup_context
from courses.views.course_homepage import add_course_homepage_info, get_course_outcome
from courses.views.course_homeworks import get_homeworks_for_course, homework_rows_for_cohort
from courses.views.course_primary_action import cohort_primary_action
from courses.views.course_projects import (
    project_rows_for_cohorts,
    projects_by_cohort_for_viewer,
)
from courses.views.family_primary_action import (
    APPLICATION,
    REGISTERED,
    cohort_is_running,
    cohort_words,
    family_primary_action,
    intent_href,
    upcoming_cohort,
)
from courses.views.registration_marketing import registration_marketing
from courses.views.site_project_gallery import decorate_gallery_rows, gallery_path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CoursePageData:
    course: Cohort
    user: object
    homeworks: list
    projects: list
    registration_campaign: object
    next_edition_campaign: object = None
    #: The cohort's public values, read as one shared value (``_cohort_public``).
    public: dict | None = None


@dataclass(frozen=True)
class CourseFamilyEdition:
    """Public data for one visible edition on a course-family page."""

    cohort: Cohort
    projects: list


def active_registration_campaign_for_course(
    course: Cohort,
) -> RegistrationCampaign | None:
    """The campaign promoting this exact edition. One definition, owned by the service."""

    return active_campaign_for_cohort(course)


def has_completed_projects(projects) -> bool:
    for project in projects:
        if project.state == ProjectState.COMPLETED.value:
            return True
    return False


def _authenticated_course_progress(
    user,
    course: Cohort,
    registration_campaign: RegistrationCampaign | None,
) -> dict:
    context = _course_enrollment_progress(user, course)
    context["has_registration"] = _has_course_registration(
        user,
        registration_campaign,
    )
    return context


def _course_enrollment_progress(user, course: Cohort) -> dict:
    from courses.services.learner_state import learner_value_active

    if learner_value_active():
        from courses.services.learner_state import learner_enrollments

        enrollment = next((e for e in learner_enrollments(user) if e.course_id == course.pk), None)
        if enrollment is None:
            return {
                "has_enrollment": False,
                "total_score": None,
                "certificate_url": None,
            }
    else:
        try:
            enrollment = Enrollment.objects.get(
                student=user,
                course=course,
            )
        except Enrollment.DoesNotExist:
            return {
                "has_enrollment": False,
                "total_score": None,
                "certificate_url": None,
            }

    return {
        "has_enrollment": True,
        "total_score": enrollment.total_score,
        "certificate_url": enrollment.certificate_url,
    }


def _has_course_registration(
    user,
    registration_campaign: RegistrationCampaign | None,
) -> bool:
    if not registration_campaign:
        return False

    email = user.email or ""
    stripped_email = email.strip()
    email_normalized = stripped_email.lower()
    from courses.services.learner_state import learner_value_active

    if learner_value_active():
        from courses.services.learner_state import learner_registrations

        return any(
            r.campaign_id == registration_campaign.pk and r.email_normalized == email_normalized
            for r in learner_registrations(user)
        )
    return CourseRegistration.objects.filter(
        campaign=registration_campaign,
        email_normalized=email_normalized,
    ).exists()


def course_user_context(
    user,
    course: Cohort,
    registration_campaign: RegistrationCampaign | None,
) -> dict:
    if not user.is_authenticated:
        return {
            "has_enrollment": False,
            "total_score": None,
            "certificate_url": None,
            "has_registration": False,
        }

    return _authenticated_course_progress(
        user,
        course,
        registration_campaign,
    )


def assignments_visible_to(course: Cohort, user) -> bool:
    """Return whether this reader sees the cohort's assignment rows.

    A cohort its source has not published yet is still being prepared -- the
    homework is drafted and its deadlines move -- so a signed-out visitor gets
    the modules alone, without assignment links and countdowns that are not
    final.  A signed-in learner keeps every path they work from.
    """

    return bool(user.is_authenticated or course.visible)


def registered_learner_count(
    registration_campaign: RegistrationCampaign | None,
) -> int | None:
    """Return the published registration total, or ``None`` when there is no published count.

    This is the same accessor the registration page renders, so the two surfaces can never
    quote different numbers for one cohort.
    """

    if registration_campaign is None:
        return None
    public_count = public_course_registration_count(registration_campaign)
    if public_count is None:
        return None
    return public_count.count


def cohort_materials_link(cohort: Cohort) -> tuple[str, bool]:
    """Return where this cohort's materials start, and whether that is on this site.

    Same reasoning as the family landing's materials link: a cohort whose
    curriculum was imported (real SharedModule rows) keeps the visitor on
    the platform instead of sending them to the source repository.
    """

    if cohort.curriculum_format == CurriculumFormat.SHARED:
        first_module = (
            SharedModule.objects.filter(
                curriculum__course=cohort.course,
                published=True,
                retired_at__isnull=True,
            )
            .order_by("position", "id")
            .first()
        )
        if first_module is not None:
            return (
                reverse("shared_module", args=[cohort.course.slug, first_module.slug]),
                True,
            )
    return cohort.github_repo_url, False


def course_lede(course: Cohort) -> str:
    """The cohort page's lede and description: the course's written promise.

    The cohort's own outcome, else the course's.  A cohort description is only
    the fallback (``get_course_outcome``), because an authored one can be the
    edition's schedule ("starts Mon 16 Nov; teaching ends ..."), and dates are
    not a promise; the deadlines below carry them (owner feedback 2026-12-06).
    """

    family_outcome = getattr(course.course, "outcome", "") if course.course_id else ""
    return course.outcome or family_outcome or get_course_outcome(course)


def current_homework_url(course, homeworks) -> str:
    """The page of the earliest open homework this reader has not submitted.

    ``homeworks`` are the page's rows, already in deadline order and already
    carrying ``submitted`` for the signed-in reader.
    """

    for homework in homeworks:
        if homework.state == HomeworkState.OPEN.value and not getattr(homework, "submitted", False):
            return f"/courses/{course.course.slug}/{course.identifier}/homework/{homework.slug}"
    return ""


def unplaced_projects(
    projects: list,
    is_module_curriculum: bool,
    curriculum_flow,
) -> list:
    """Projects that are not already placed inline in ``curriculum_flow``.

    A ``legacy`` cohort renders every project in the Projects section.  A
    ``shared``-curriculum cohort places shared modules only (never projects) in
    its flow, so all of its projects belong in the Projects section too.  A
    ``modules``-format cohort that already places its projects as
    ``CurriculumFlowItem`` rows keeps them inline without duplicating them; any
    project left out of that flow still surfaces in the Projects section.
    """

    if not is_module_curriculum:
        return projects
    placed_ids = {entry.project.pk for entry in curriculum_flow if entry.kind == "project"}
    return [project for project in projects if project.pk not in placed_ids]


def listed_modules(
    modules,
    is_module_curriculum: bool,
    curriculum_flow,
    section_projects=(),
) -> tuple:
    """The modules the progress bar counts: exactly the rows the page lists.

    A module-shaped cohort lists its curriculum flow (each module's terminal
    homework, plus any projects placed inline) and any remaining projects in the
    Projects section below it, which can still be fewer rows than the cohort
    holds -- e.g. a module not published yet.  Counting the cohort's every row
    made the bar read "0 of 6" over a list of three (owner audit 2026-12-06).
    A table cohort lists every row.
    """

    if not is_module_curriculum:
        return modules
    items = [
        entry.homework if entry.kind == "module" else entry.project
        for entry in curriculum_flow
        if entry.kind != "module" or entry.homework is not None
    ]
    items.extend(section_projects)
    return tuple(module for module in modules if any(module.item is item for item in items))


def _cohort_application_status(
    user,
    course: Cohort,
    registration_campaign: RegistrationCampaign | None,
    wall_context: dict,
) -> str | None:
    """The reader's application status for this cohort, when it asks for approval.

    The cohort wall's row decides where the cohort gates participation;
    otherwise the reader's row in the campaign promoting this cohort, counted
    only when that campaign asks for approval.  Display only.
    """

    if wall_context["registration_wall"] and wall_context["registration_wall_status"]:
        return wall_context["registration_wall_status"]
    if registration_campaign is None or not getattr(user, "is_authenticated", False):
        return None
    from courses.services.learner_state import learner_value_active

    if learner_value_active():
        from courses.services.learner_state import learner_registrations

        rows = learner_registrations(user)
    else:
        from courses.services.viewer_state import viewer_registrations

        rows = viewer_registrations(user)
    row = next(
        (r for r in rows if r.campaign_id == registration_campaign.pk),
        None,
    )
    return application_status(row, campaign=registration_campaign, cohort=course)


def _point_share_step_at_invite(setup_context: dict, invite_link) -> None:
    """Point the share step at the invite panel's own share intent.

    The setup steps are built with no invite link (so a finished or dismissed
    setup skips the invite reads entirely); when the list does show and the
    reader does have a link, the share step reuses ``invite_link.x_share_url``
    verbatim -- the exact intent the panel renders.  It does not regenerate a
    draft from this page's edition: the panel's draft is built from the
    family's promoted edition, which can carry a different start date than
    the edition the page shows, and one post must not depend on which button
    a reader picks.
    """

    setup = setup_context.get("cohort_setup")
    steps = setup.get("steps") if setup is not None else None
    if not steps:
        return
    for index, step in enumerate(steps):
        if getattr(step, "key", "") == "share":
            steps[index] = dataclasses.replace(step, action_url=invite_link.x_share_url)


def course_page_context(data: CoursePageData, *, request=None) -> dict:
    has_completed_course_projects = has_completed_projects(data.projects)
    modules = course_modules(data.homeworks, data.projects)
    is_module_curriculum = data.course.curriculum_format in (
        CurriculumFormat.MODULES,
        CurriculumFormat.SHARED,
    )
    curriculum_flow = data.public.get("curriculum_flow") if data.public is not None else None
    if curriculum_flow is None:
        curriculum_flow = build_curriculum_flow(data.course, data.homeworks, data.projects)
    section_projects = unplaced_projects(
        data.projects,
        is_module_curriculum,
        curriculum_flow,
    )
    public = data.public if data.public is not None else _cohort_public_values(data.course)
    materials_url, materials_on_platform = public["materials"]
    user_context = course_user_context(
        data.user,
        data.course,
        data.registration_campaign,
    )
    wall_context = registration_wall_context(data.course, data.user)
    course_editions = public["editions"]
    # The family's state today and this cohort's place in it
    # (courses/course_state.py): a running cohort is joined, never "closed".
    today = timezone.localdate(timezone.now())
    state_cohorts = _state_cohorts(data.course, course_editions)
    last_deadlines = public["last_deadlines"]
    course_state = family_course_state(state_cohorts, today, last_deadlines=last_deadlines)
    cohort_running = live_cohort_is_running(data.course, today, last_deadlines.get(data.course.pk))
    is_self_paced_cohort = data.course.delivery_mode == DeliveryMode.SELF_PACED.value
    cohort_last_deadline = last_deadlines.get(data.course.pk)
    is_past_cohort = (
        not cohort_running
        and not is_self_paced_cohort
        and (
            bool(data.course.finished)
            or (data.course.end_date is not None and data.course.end_date < today)
            or (cohort_last_deadline is not None and cohort_last_deadline < today)
        )
    )
    primary_action = cohort_primary_action(
        registration_wall_blocked=wall_context["registration_wall_blocked"],
        registration_campaign=data.registration_campaign,
        # A self-paced edition is never "closed": its way in is module 1.
        next_edition_campaign=None if is_self_paced_cohort else data.next_edition_campaign,
        has_enrollment=user_context["has_enrollment"],
        has_registration=user_context["has_registration"],
        materials_url=materials_url,
        materials_on_platform=materials_on_platform,
        current_homework_url=current_homework_url(data.course, data.homeworks),
        cohort_running=cohort_running,
        cohort_year=str(data.course.identifier)
        if str(data.course.identifier).isdigit()
        else str(data.course.year),
        next_edition_label=course_state.primary_label,
    )
    past_cohort_registered_count = (
        public.get("registered_count", 0)
        if is_past_cohort and (primary_action is None or primary_action.kind != "register")
        else 0
    )
    # The registration count is social proof beside the registration button
    # only; a learner who is already in sees no count, so no count is read
    # for them.  A cold process still memoizes the one COUNT for the next
    # render (courses/services/registration_counts.py).
    signup_count = (
        registered_learner_count(data.registration_campaign)
        if primary_action is not None and primary_action.kind == "register"
        else None
    )
    if is_self_paced_cohort and not curriculum_flow:
        # A self-paced edition places no modules of its own: its curriculum is
        # the family's shared modules, listed here as the family page lists them.
        curriculum_flow = public["self_paced_flow"]
        is_module_curriculum = is_module_curriculum or bool(curriculum_flow)
    assignments_visible = assignments_visible_to(data.course, data.user)
    viewer = request if request is not None else data.user
    now = timezone.now()
    cohort_module_steps = (
        cohort_module_schedule_rows(
            data.course,
            curriculum_flow,
            assignments_visible=assignments_visible,
            is_authenticated=data.user.is_authenticated,
            viewer=viewer,
            now=now,
        )
        if is_module_curriculum and curriculum_flow
        else ()
    )
    cohort_homework_steps = (
        cohort_homework_schedule_rows(
            data.course,
            data.homeworks,
            is_authenticated=data.user.is_authenticated,
            viewer=viewer,
            now=now,
        )
        if not is_module_curriculum and data.homeworks and assignments_visible
        else ()
    )
    cohort_project_steps = (
        cohort_project_schedule_rows(
            data.course,
            section_projects,
            is_authenticated=data.user.is_authenticated,
            viewer=viewer,
            now=now,
        )
        if section_projects and assignments_visible
        else ()
    )
    context = {
        "course": data.course,
        "course_family": data.course.course,
        "course_slug": data.course.course.slug,
        "cohort_identifier": data.course.identifier,
        "homeworks": data.homeworks,
        "projects": data.projects,
        "section_projects": section_projects,
        "course_modules": modules,
        "curriculum_flow": curriculum_flow,
        "cohort_module_steps": cohort_module_steps,
        "cohort_homework_steps": cohort_homework_steps,
        "cohort_project_steps": cohort_project_steps,
        "has_projects_section": has_projects_section(data.course),
        "is_module_curriculum": is_module_curriculum,
        "materials_url": materials_url,
        "materials_on_platform": materials_on_platform,
        "primary_action": primary_action,
        "course_state": course_state,
        "cohort_running": cohort_running,
        "is_self_paced_cohort": is_self_paced_cohort,
        "is_past_cohort": is_past_cohort,
        "signup_count": signup_count,
        "past_cohort_registered_count": past_cohort_registered_count,
        "has_completed_projects": has_completed_course_projects,
        "is_authenticated": data.user.is_authenticated,
        "assignments_visible": assignments_visible,
        "registration_campaign": data.registration_campaign,
        "next_edition_campaign": data.next_edition_campaign,
        "course_lede": course_lede(data.course),
    }
    from courses.registration_confirmation import user_unconfirmed_registrations

    context["unconfirmed_registrations"] = user_unconfirmed_registrations(
        data.user, course=data.course
    )
    context["course_editions"] = course_editions
    context["other_course_editions"] = [
        edition for edition in course_editions if edition.pk != data.course.pk
    ]
    # The workspace navigation and the editions row name fixed cohort paths.
    # Reversing them once here (instead of a {% url %} tag per pill per row)
    # keeps one canonical route definition while the template renders plain
    # strings.
    family_slug = data.course.course.slug
    cohort_identifier = data.course.identifier
    context["cohort_leaderboard_url"] = f"/courses/{family_slug}/{cohort_identifier}/leaderboard"
    context["cohort_referrals_url"] = f"/courses/{family_slug}/{cohort_identifier}/invite"
    context["cohort_dashboard_url"] = f"/courses/{family_slug}/{cohort_identifier}/dashboard"
    context["cohort_enrollment_url"] = f"/courses/{family_slug}/{cohort_identifier}/enrollment"
    context["cohort_calendar_url"] = f"/courses/{family_slug}/{cohort_identifier}/calendar.ics"
    context["project_submissions_url"] = (
        f"/courses/projects?course={family_slug}&cohort={cohort_identifier}"
    )
    for edition in course_editions:
        # Plain strings for the editions row (instead of a {% url %} tag per
        # row): one canonical route definition, still rendered without a
        # resolver pass per pill.
        edition.cohort_page_url = f"/courses/{family_slug}/{edition.identifier}"
    context.update(user_context)
    context.update(wall_context)
    context["application_status"] = _cohort_application_status(
        data.user, data.course, data.registration_campaign, wall_context
    )
    # The learner's personal invite link only renders under "Your first steps"
    # (courses/_cohort_setup.html), so it is only read while that list shows:
    # a dismissed or finished setup skips the invite-code and invite-count
    # reads entirely.  The share step's URL is refreshed onto the invite link
    # below without re-reading the Slack state.
    is_learner = user_context["has_enrollment"] or user_context["has_registration"]
    setup_context = cohort_setup_context(
        data.user,
        data.course,
        is_learner=is_learner,
        invite_link=None,
    )
    invite_link = None
    if setup_context.get("cohort_setup") is not None:
        invite_link = invite_link_for_family(
            data.user,
            data.course.course,
            cohorts=course_editions,
            campaigns=public.get("editions_campaigns"),
        )
        if invite_link is not None:
            _point_share_step_at_invite(setup_context, invite_link)
    context["invite_link"] = invite_link
    context.update(setup_context)
    # The submitted counts are this learner's own, so the bar is only drawn for the
    # signed-in learner whose enrolment produced them.
    context["submission_progress"] = (
        submission_progress(
            listed_modules(modules, is_module_curriculum, curriculum_flow, section_projects)
        )
        if data.user.is_authenticated and user_context["has_enrollment"]
        else None
    )
    return context


def _shared_modules_flow(family: Course) -> tuple[ModuleFlowItem, ...]:
    """The family's published shared modules as a cohort page's module rows."""

    modules = (
        SharedModule.objects.filter(
            curriculum__course=family,
            published=True,
            retired_at__isnull=True,
        )
        .only("slug", "title")
        .order_by("position", "id")
    )
    return tuple(
        ModuleFlowItem(
            position=index,
            module=module,
            units=(),
            homework=None,
            url=reverse("shared_module", args=[family.slug, module.slug]),
        )
        for index, module in enumerate(modules, start=1)
    )


def course_page_data(
    course_slug: str,
    user,
    cohort_identifier: str | int | None = None,
    *,
    public: dict | None = None,
) -> CoursePageData:
    if public is None:
        public = _cohort_public(course_slug, cohort_identifier)
    course = public["cohort"]
    now = timezone.now()
    # The homework and project rows are the same for every reader; only the
    # reader's own submissions are layered on per request.  Each request gets
    # its own unpickled copy of the shared rows, so decorating them in place
    # never leaks into another request.
    homeworks = get_homeworks_for_course(
        course,
        user,
        rows=public["homework_rows"],
    )
    projects = projects_by_cohort_for_viewer(
        public["project_rows"],
        [course.pk],
        user,
    ).get(course.pk, [])
    add_course_homepage_info(course, now, homeworks=homeworks, projects=projects)
    if "registration_campaign" in public:
        registration_campaign = public["registration_campaign"]
        next_edition_campaign = public.get("next_edition_campaign")
    else:
        registration_campaign = active_registration_campaign_for_course(course)
        # Only a closed edition offers the next one, so this is never a second Register
        # button beside the first: the template reaches it only when no campaign promotes
        # this edition.
        next_edition_campaign = (
            None if registration_campaign is not None else next_edition_campaign_for_cohort(course)
        )
    return CoursePageData(
        course=course,
        user=user,
        homeworks=homeworks,
        projects=projects,
        registration_campaign=registration_campaign,
        next_edition_campaign=next_edition_campaign,
        public=public,
    )


def _state_cohorts(cohort: Cohort, editions) -> list[Cohort]:
    state_cohorts = list(editions)
    if all(edition.pk != cohort.pk for edition in state_cohorts):
        state_cohorts.append(cohort)
    return state_cohorts


def _cohort_public_values(cohort: Cohort) -> dict:
    """Everything public on a cohort page besides the row itself (no reader, no cache)."""

    from courses.services.registration_campaigns import active_campaigns_for_cohorts

    editions = visible_course_editions(cohort)
    homeworks = homework_rows_for_cohort(cohort)
    projects = project_rows_for_cohorts([cohort.pk])
    state_cohorts = _state_cohorts(cohort, editions)
    editions_campaigns = active_campaigns_for_cohorts(state_cohorts)
    registration_campaign = active_registration_campaign_for_course(cohort)
    next_edition_campaign = (
        None if registration_campaign is not None else next_edition_campaign_for_cohort(cohort)
    )
    return {
        "cohort": cohort,
        "homework_rows": homeworks,
        "project_rows": projects,
        # Flow entries point at the same assignment objects within this
        # snapshot. Each render decorates its own copy of those objects in
        # place, so the timeline gets current viewer badges without rebuilding
        # the public placements and their URLs.
        "curriculum_flow": build_curriculum_flow(cohort, homeworks, projects),
        "materials": cohort_materials_link(cohort),
        "editions": editions,
        "editions_campaigns": editions_campaigns,
        "registration_campaign": registration_campaign,
        "next_edition_campaign": next_edition_campaign,
        "last_deadlines": cohort_last_deadlines([edition.pk for edition in state_cohorts]),
        "self_paced_flow": (
            _shared_modules_flow(cohort.course)
            if cohort.delivery_mode == DeliveryMode.SELF_PACED.value
            else ()
        ),
        "series_path": cohort_series_path(cohort),
        "registered_count": (
            CourseRegistration.objects.filter(course=cohort)
            .values("email_normalized")
            .distinct()
            .count()
        ),
    }


def _public_cohort_series_slugs(cohort_id):
    from community_base.events.models import Event

    from event_registrants.models import CohortSignupEvents
    from events.lifecycle import PUBLISHED_STATUSES

    published_events = Event.objects.filter(
        event_series_id=OuterRef("event_series_id"), status__in=PUBLISHED_STATUSES
    )
    return CohortSignupEvents.objects.filter(
        Exists(published_events),
        cohort_id=cohort_id,
        event_series__is_active=True,
        event_series__visibility="public",
    ).values_list("event_series__slug", flat=True)


def cohort_series_path(cohort) -> str:
    """The linked public series with a published event, if one exists."""

    if hasattr(cohort, "page_series_slug"):
        slug = cohort.page_series_slug
    else:
        slug = _public_cohort_series_slugs(cohort.pk).first()
    return f"/events/series/{slug}" if slug else ""


def _cohort_public(course_slug: str, cohort_identifier: str | int | None) -> dict:
    public = cohort_public_or_none(course_slug, cohort_identifier)
    if public is None:
        raise Http404("No Cohort matches the given query.")
    return public


_COHORT_PUBLIC_CACHE: SharedTTLCache[tuple[str, str, str, tuple[str, ...]], dict | None] = (
    SharedTTLCache(
        "courses.cohort_public",
        ttl_seconds=float(COUNT_FRESHNESS_SECONDS),
        invalidated_by_labels=frozenset(
            {
                "courses.course",
                "courses.cohort",
                "courses.homework",
                "courses.project",
                "courses.cohortsharedmodule",
                "courses.sharedmodule",
                "courses.sharedcurriculum",
                "courses.module",
                "courses.unit",
                "courses.curriculumflowitem",
                "courses.registrationcampaign",
                "event_registrants.cohortsignupevents",
                "events.event",
                "events.eventseries",
            }
        ),
    )
)


def _cohort_public_savepoint_scope() -> tuple[str, ...]:
    savepoints = getattr(connection, "savepoint_ids", None)
    return tuple(savepoints) if savepoints else ()


def cohort_public_cache_entry(
    course_slug: str, cohort_identifier: str | int | None
) -> tuple[
    SharedTTLCache[tuple[str, str, str, tuple[str, ...]], dict | None],
    tuple[str, str, str, tuple[str, ...]],
]:
    """The ``(cache, key)`` pair for batching ``cohort_public_or_none`` with ``LearnerState``."""

    identifier = "" if cohort_identifier is None else str(cohort_identifier)
    today = timezone.localdate(timezone.now()).isoformat()
    return (
        _COHORT_PUBLIC_CACHE,
        (course_slug, identifier, today, _cohort_public_savepoint_scope()),
    )


def cohort_public_or_none(course_slug: str, cohort_identifier: str | int | None) -> dict | None:
    """The routed cohort's public values as one ``SharedTTLCache`` entry.

    Stored in ``CACHES["default"]`` so signed-in cohort GETs batch it with
    ``LearnerState`` and lapsed chrome in one ``default.get_many`` (no
    ``anonymous_pages`` generation/manifest round trips).  Bucketed by day
    because the last deadlines are read against today.  An unknown cohort is
    kept as ``None`` and still answers 404.
    """

    identifier = "" if cohort_identifier is None else str(cohort_identifier)
    cache_obj, cache_key = cohort_public_cache_entry(course_slug, cohort_identifier)

    def build() -> dict | None:
        rows = Cohort.objects.select_related("course").annotate(
            page_series_slug=Subquery(_public_cohort_series_slugs(OuterRef("pk")).order_by()[:1]),
        )
        cohort = (
            rows.filter(course__slug=course_slug, identifier=identifier).first()
            if identifier
            else rows.filter(slug=course_slug).first()
        )
        return None if cohort is None else _cohort_public_values(cohort)

    return cache_obj.get_or_compute(cache_key, build)


_FAMILY_LEARNER_STATE_VERSION = 1


def _family_learner_entry_key(user_id: Any) -> str:
    return f"learner-state:family:v{_FAMILY_LEARNER_STATE_VERSION}:{user_id}"


_FAMILY_ENROLLMENT_FIELDS = {
    "id": "pk",
    "course_id": "course_id",
    "family_id": "course__course_id",
    "delivery_mode": "course__delivery_mode",
    "visible": "course__visible",
    "year": "course__year",
    "identifier": "course__identifier",
    "start_date": "course__start_date",
    "end_date": "course__end_date",
    "finished": "course__finished",
    "total_score": "total_score",
    "certificate_url": "certificate_url",
    "disable_learning_in_public": "disable_learning_in_public",
    "course_slug": "course__slug",
    "family_slug": "course__course__slug",
}
_FAMILY_REGISTRATION_FIELDS = {
    "id": "pk",
    "user_id": "user_id",
    "campaign_id": "campaign_id",
    "course_id": "course_id",
    "course_slug": "course__slug",
    "course_title": "course__title",
    "course_identifier": "course__identifier",
    "course_requires_approval": "course__requires_registration_approval",
    "family_slug": "course__course__slug",
    "campaign_slug": "campaign__slug",
    "campaign_title": "campaign__title",
    "campaign_current_course_id": "campaign__current_course_id",
    "campaign_requires_approval": "campaign__requires_approval",
    "status": "status",
    "email_confirmed": "email_confirmed",
    "email": "email",
    "email_normalized": "email_normalized",
    "accepted_newsletter": "accepted_newsletter",
    "referred_by_id": "referred_by_id",
    "created_at": "created_at",
    "rollover": "rollover",
}


def _family_learner_rows(user: Any, email: str) -> tuple[list[dict], list[dict], bool]:
    """Read both ordered snapshots and the event newsletter tick with one portable UNION ALL.

    The third part answers the event half of ``has_newsletter_decision``
    (intake 61a4d1af): a member with no newsletter decision who sees a
    registration form used to pay one live ``EXISTS`` on every request.
    """

    from django.conf import settings
    from django.db import connections
    from django.db.models import F, Value, Window
    from django.db.models.functions import JSONObject, RowNumber
    from django.utils.dateparse import parse_date, parse_datetime

    def snapshot_rows(query, kind, fields, ordering):
        return (
            query.order_by()
            .annotate(
                snapshot_kind=Value(kind),
                snapshot_position=Window(RowNumber(), order_by=ordering),
                snapshot_payload=JSONObject(**{name: F(field) for name, field in fields.items()}),
            )
            .values_list("snapshot_kind", "snapshot_position", "snapshot_payload")
        )

    enrollments = snapshot_rows(
        Enrollment.objects.filter(student_id=user.pk),
        "enrollment",
        _FAMILY_ENROLLMENT_FIELDS,
        ["-course__year", "-course_id"],
    )
    registrations = snapshot_rows(
        CourseRegistration.objects.filter(
            Q(user_id=user.pk) | Q(email_normalized=email) if email else Q(user_id=user.pk)
        ),
        "registration",
        _FAMILY_REGISTRATION_FIELDS,
        ["-updated_at", "-pk"],
    )
    from community_base.events.models import EventRegistration

    event_identity = Q(user_id=user.pk)
    if email:
        event_identity |= Q(normalized_email=email)
    event_consents = snapshot_rows(
        EventRegistration.objects.filter(event_identity, newsletter_consent=True),
        "event_consent",
        {"id": "pk"},
        ["pk"],
    )
    rows = enrollments.union(registrations, event_consents, all=True).order_by(
        "snapshot_kind", "snapshot_position"
    )
    enrollment_rows: list[dict] = []
    registration_rows: list[dict] = []
    event_newsletter_consent = False
    for kind, _, row in rows:
        if kind == "event_consent":
            event_newsletter_consent = True
        elif kind == "enrollment":
            if row["family_id"] is not None:
                row["family_id"] = UUID(row["family_id"])
            for field in ("start_date", "end_date"):
                if row[field] is not None:
                    row[field] = parse_date(row[field])
            enrollment_rows.append(row)
        else:
            created_at = parse_datetime(row["created_at"])
            if created_at is not None and settings.USE_TZ and timezone.is_naive(created_at):
                created_at = timezone.make_aware(created_at, connections[rows.db].timezone)
            row["created_at"] = created_at
            registration_rows.append(row)
    return enrollment_rows, registration_rows, event_newsletter_consent


def _build_family_learner_state(user: Any, email: str) -> Any:
    """Load only the enrollments and registrations a family page can display."""

    from courses.services.learner_state import (
        EnrollmentSnapshot,
        LearnerState,
        RegistrationSnapshot,
    )

    enrollments, registrations, event_newsletter_consent = _family_learner_rows(user, email)
    for row in enrollments:
        row["family_slug"] = row["family_slug"] or ""
    for row in registrations:
        for field in ("course_slug", "course_title", "course_identifier", "family_slug"):
            row[field] = row[field] or ""
        row["course_requires_approval"] = bool(row["course_requires_approval"])

    return LearnerState(
        user_id=user.pk,
        email=email,
        enrollments=tuple(EnrollmentSnapshot(**row) for row in enrollments),
        registrations=tuple(RegistrationSnapshot(**row) for row in registrations),
        event_newsletter_consent=event_newsletter_consent,
    )


def _batch_family_default_reads(
    course_slug: str,
    scope: tuple[str, ...],
    user: Any,
    public_key: str | None,
) -> tuple[dict | None, tuple[str, Any, Any, Any, str] | None]:
    """Fetch the public page, its fallback row, chrome and learner state together."""

    from content.catalogue import _SYNCED_STAMPS_CACHE
    from core import ttl_cache
    from core.cache_backends import DeferredCacheValue
    from core.db_router import request_has_written
    from core.navigation import navigation_shared_read
    from core.request_cache import current_memo
    from core.site_settings import announcement_shared_read
    from courses.services import learner_state as ls

    memo = current_memo()
    if memo is None:
        return None, None

    held = memo.setdefault(ttl_cache._PREFETCH_MEMO_KEY, {})
    row_key = (course_slug, scope)
    entries: list[tuple[SharedTTLCache[Any, Any], Any]] = [(_FAMILY_ROW_CACHE, row_key)]
    if not _SYNCED_STAMPS_CACHE.holds("all"):
        entries.append((_SYNCED_STAMPS_CACHE._shared, "all"))
    entries.extend(
        entry for entry in (announcement_shared_read(), navigation_shared_read()) if entry
    )
    pairs = [(cache._generation_key(), cache._entry_key(key)) for cache, key in entries]
    keys = [key for pair in pairs if pair not in held for key in pair]
    deferred_keys = {
        _FAMILY_ROW_CACHE._entry_key(row_key),
        _SYNCED_STAMPS_CACHE._shared._entry_key("all"),
    }
    if public_key is not None:
        keys.append(public_key)

    learner_keys = None
    if (
        getattr(user, "is_authenticated", False)
        and user.pk is not None
        and ls.learner_value_active()
        and ls.built_learner_state(user) is None
        and not request_has_written()
    ):
        email = ls._normalized_email(user)
        u_key = ls._user_stamp_key(user.pk)
        e_key = ls._email_stamp_key(email)
        s_key = ls._entry_key(user.pk)
        f_key = _family_learner_entry_key(user.pk)
        keys.extend((u_key, e_key, s_key, f_key))
        deferred_keys.add(s_key)
        learner_keys = (email, u_key, e_key, s_key, f_key)

    try:
        backend = SharedTTLCache._backend()
        keys = list(dict.fromkeys(keys))
        found = (
            backend.get_many(keys, deferred_keys=deferred_keys)
            if getattr(backend, "supports_deferred_get_many", False)
            else backend.get_many(keys)
        )
    except Exception:
        return None, None

    public = _family_public_from_entry(
        found.get(public_key) if public_key is not None else None,
        found.get(_FAMILY_ROW_CACHE._generation_key()) or "",
    )
    for pair in pairs:
        held.setdefault(pair, {key: found[key] for key in pair if key in found})

    if learner_keys is None:
        return public, None

    email, u_key, e_key, s_key, f_key = learner_keys
    u_stamp = found.get(u_key)
    e_stamp = found.get(e_key)
    raw_family = found.get(f_key)
    # A validated family entry already has everything this page uses.
    if not _valid_family_learner_entry(raw_family, user.pk, u_stamp, e_stamp):
        raw_full = found.get(s_key)
        try:
            if isinstance(raw_full, DeferredCacheValue):
                raw_full = raw_full.load()
        except Exception:
            raw_full = None
        if (
            isinstance(raw_full, dict)
            and raw_full.get("user_id") == user.pk
            and raw_full.get("user_stamp") == u_stamp
            and raw_full.get("email_stamp") == e_stamp
            and isinstance(raw_full.get("state"), ls.LearnerState)
        ):
            memo[ls._MEMO_KEY] = raw_full["state"]
            return public, None
    return public, (email, u_stamp, e_stamp, raw_family, f_key)


def _valid_family_learner_entry(raw: Any, user_id: Any, user_stamp: Any, email_stamp: Any) -> bool:
    return (
        isinstance(raw, dict)
        and raw.get("user_id") == user_id
        and raw.get("user_stamp") == user_stamp
        and raw.get("email_stamp") == email_stamp
        and isinstance(raw.get("enrollments"), tuple)
        and isinstance(raw.get("registrations"), tuple)
    )


def _seed_or_build_family_learner_state(
    user: Any,
    pending_learner: tuple[str, Any, Any, Any, str],
) -> None:
    """Seed the request from the family snapshot or load its two row sets."""

    from core.db_router import request_has_written
    from core.request_cache import current_memo
    from courses.services import learner_state as ls

    memo = current_memo()
    if memo is None or not ls.learner_value_active() or ls.built_learner_state(user) is not None:
        return
    if request_has_written():
        return

    email, u_stamp, e_stamp, raw_family, f_key = pending_learner
    if _valid_family_learner_entry(raw_family, user.pk, u_stamp, e_stamp):
        memo[ls._MEMO_KEY] = ls.LearnerState(
            user_id=user.pk,
            email=email,
            enrollments=raw_family["enrollments"],
            registrations=raw_family["registrations"],
            # Absent from entries stored before it was read: unknown.
            event_newsletter_consent=raw_family.get("event_newsletter_consent"),
        )
        return

    state = _build_family_learner_state(user, email)
    memo[ls._MEMO_KEY] = state
    if request_has_written():
        return
    try:
        SharedTTLCache._backend().set(
            f_key,
            {
                "user_id": user.pk,
                "user_stamp": u_stamp,
                "email_stamp": e_stamp,
                "enrollments": state.enrollments,
                "registrations": state.registrations,
                "event_newsletter_consent": state.event_newsletter_consent,
            },
            ls.LEARNER_STATE_TTL_SECONDS,
        )
    except Exception:
        logger.warning("family learner state store failed", exc_info=True)


def course_family_page_data(course_slug: str) -> Course:
    """The visible family with its cohorts, shared across workers."""

    scope = _savepoint_scope()

    def load() -> Course | None:
        family = (
            Course.objects.prefetch_related("cohorts")
            .filter(slug=course_slug, visible=True)
            .first()
        )
        if family is not None:
            # The family's length rides in the cached row, so a warm render
            # on any worker reads no curriculum for it.
            Course.prime_duration_weeks([(family, family.cohorts.all())])
        return family

    family = _FAMILY_ROW_CACHE.get_or_compute((course_slug, scope), load)
    if family is None:
        raise Http404("No Course matches the given query.")
    return family


def _warm_family_templates() -> None:
    """Compile the course shell and registration branches during worker warmup."""

    from django.template import TemplateDoesNotExist, TemplateSyntaxError
    from django.template.base import Node
    from django.template.library import InclusionNode
    from django.template.loader import get_template
    from django.template.loader_tags import ExtendsNode, IncludeNode

    # The hero's action is supplied through a template variable. Its other
    # dependencies and the registration branches are literal template names.
    pending = ["courses/course_family.html", "courses/_family_primary_action.html"]
    seen: set[str] = set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        try:
            template = get_template(name).template
        except (TemplateDoesNotExist, TemplateSyntaxError):
            continue
        partials = (template.extra_data or {}).get("partials", {})
        for nodes in (template.nodelist, *(partial.nodelist for partial in partials.values())):
            for node in nodes.get_nodes_by_type(Node):
                if isinstance(node, ExtendsNode):
                    target = node.parent_name.var
                elif isinstance(node, IncludeNode):
                    target = node.template.var
                elif isinstance(node, InclusionNode):
                    target = node.filename
                else:
                    continue
                if isinstance(target, str):
                    pending.append(target)


def warm_course_family_pages() -> int:
    """Build every visible family's anonymous page context once, at worker boot.

    A fresh gunicorn worker otherwise pays the course page's one-off work
    (synced docs and FAQ parsing, knowledge-base reads, family curriculum and
    gallery) on its first live ``/courses/<slug>`` request: measured on prod
    data 585 ms after the generic boot warmup versus 219 ms with this one
    (intake f74583be).  Rolling deploys restart every worker, so these cold
    renders sat in the route's p95.  Reads only, anonymous viewer, no request:
    nothing personal is cached and no analytics event is recorded.  A family
    that fails is skipped so one bad row never blocks the worker boot.
    """

    from django.contrib.auth.models import AnonymousUser

    from core.request_cache import bind_request_memo, reset_request_memo

    _warm_family_templates()
    warmed = 0
    slugs = list(
        Course.objects.filter(visible=True).order_by("slug").values_list("slug", flat=True)
    )
    for slug in slugs:
        token = bind_request_memo()
        try:
            course_family_page_context(course_family_page_data(slug), AnonymousUser())
            warmed += 1
        except Exception:
            logger.warning("course_family_warmup_failed")
        finally:
            reset_request_memo(token)
    return warmed


def visible_course_editions(course: Cohort) -> list[Cohort]:
    """Return the visible editions in the family, newest first."""

    return list(
        Cohort.objects.filter(
            course=course.course,
            visible=True,
        ).order_by("-year", "-id")
    )


#: The longest opening sentence a compact instructor card keeps.
_INSTRUCTOR_LINE_MAX = 90
_INSTRUCTOR_ROLE_MAX = 80


def _instructor_role(record: dict[str, Any]) -> str:
    """Short 1-line role/title for the course landing's instructor grid.

    Uses the person's explicit ``role`` when present; otherwise distils a
    concise role from a bio opening like "<Name> is <role> and an instructor
    of <course>." so the grid never renders a multi-sentence bio paragraph.
    """

    role = str(record.get("role") or "").strip()
    if role:
        return role
    name = str(record.get("name") or "").strip()
    for block in record.get("bio_blocks") or ():
        if block.get("kind") != "paragraph":
            continue
        first = re.split(r"(?<=[.!?])\s+", str(block.get("text", "")).strip(), maxsplit=1)[0]
        if not first:
            continue
        pattern = (
            rf"^{re.escape(name)}\s+is\s+(?:an?\s+)?"
            if name
            else r"^[A-Z][^.]*?\s+is\s+(?:an?\s+)?"
        )
        distilled, count = re.subn(pattern, "", first, count=1, flags=re.IGNORECASE)
        if not count:
            return ""
        distilled = re.sub(
            r"\s+and\s+(?:an?\s+)?instructor\s+(?:of|for|on)\b.*$",
            "",
            distilled,
            flags=re.IGNORECASE,
        ).strip(" .")
        if distilled and len(distilled) <= _INSTRUCTOR_ROLE_MAX:
            return distilled[0].upper() + distilled[1:]
        return ""
    return ""


def _instructor_line(record: dict[str, Any]) -> str:
    """At most one short sentence under an instructor's name, or ``""``.

    The role line is already the profile bio's first sentence distilled
    ("Founder of DataTalks.Club"), so a person with a role gets nothing more;
    one without gets the bio's opening sentence when it is short.
    """

    if record.get("role"):
        return ""
    for block in record.get("bio_blocks") or ():
        if block.get("kind") == "paragraph":
            first = re.split(r"(?<=[.!?])\s+", str(block.get("text", "")).strip(), maxsplit=1)[0]
            return first if len(first) <= _INSTRUCTOR_LINE_MAX else ""
    return ""


def _family_instructors(family: Any) -> tuple[dict[str, Any], ...]:
    """The family's instructors, as compact people cards.

    ``Course.instructors`` carries ``{"name", "url"}`` from the course
    repository.  Each is matched by name to its published person record and
    turned into the same ``{key, name, public_path}`` credit an event speaker
    is, then joined to that profile by the events' own adapter
    (``content.event_speakers``), so the portrait, profile link and role are
    the ones ``/events/<slug>`` shows.  The course page draws the compact
    form of the shared ``public/_person_about.html`` block (owner feedback
    2026-12-09, "too verbose"): face, linked name, role and at most one
    short sentence -- no full bio, topics list or outside links.  An
    instructor with no published profile keeps their name, unlinked, over
    the initials disc; a missing profile is a data fix, not a silent drop.
    """

    from content import catalogue
    from content.event_speakers import event_speaker_records

    try:
        people_by_slug = catalogue.chip_people_by_slug()
        people_by_path = catalogue.chip_people_by_path()
    except Exception:
        people_by_slug, people_by_path = {}, {}
    by_name: dict[str, dict[str, Any]] = {}
    for person in sorted(people_by_slug.values(), key=lambda row: str(row.get("slug", ""))):
        title = str(person.get("title") or "").strip().casefold()
        if title:
            by_name.setdefault(title, person)
    credits: list[dict[str, Any]] = []
    for instructor in family.instructors or ():
        if not isinstance(instructor, dict):
            continue
        name = str(instructor.get("name", "")).strip()
        if not name:
            continue
        person = by_name.get(name.casefold(), {})
        public_path = str(person.get("public_path") or "")
        credits.append(
            {
                "key": str(person.get("slug") or ""),
                "name": name,
                "public_path": public_path if public_path.startswith("/") else "",
            }
        )
    records = event_speaker_records(
        credits, people_by_slug=people_by_slug, people_by_path=people_by_path
    )
    result = []
    for record in records:
        role = _instructor_role(record)
        result.append(
            {
                "key": record["key"],
                "name": record["name"],
                "public_path": record["public_path"],
                "role": role,
                "line": "" if role else _instructor_line(record),
            }
        )
    return tuple(result)


def _family_sponsors(family: Any) -> dict[str, Any]:
    """The family's directory sponsors for the events' sponsor block, and their notes.

    ``courses.CourseSponsor`` rows in order, each read into the same entry an
    event page draws (``events.sponsors.sponsor_entry``: name, logo URL, and
    the ``/sponsors`` entry or the sponsor's own site), plus each link's
    non-empty ``note`` -- the line on what the sponsor provides for this course.
    No rows: no entries, and the page draws no Sponsors chapter.
    """

    from courses.models import CourseSponsor
    from events.sponsors import sponsor_entry, sponsor_link_queryset

    links = list(sponsor_link_queryset(CourseSponsor).filter(course=family))
    return {
        "entries": [sponsor_entry(link.sponsor) for link in links],
        "notes": [link.note.strip() for link in links if link.note.strip()],
    }


def family_lede(family: Course) -> str:
    """Return the family's one-line lede, or nothing when it would repeat the heading.

    ``Course.outcome`` is the written promise and is preferred whenever it exists.
    ``Course.description`` is a fallback that is only sometimes prose: a family whose
    repository has no ``SITE.md`` pointer still carries the placeholder description CMP
    seeded, which is the title again -- and a family that does have one carries raw
    README markdown, heading marker and all.  Neither belongs under an ``h1`` that
    already says the same thing, so the comparison is on normalised text rather than on
    a list of named courses: every course whose description was never written is covered,
    not the three that happen to be unwritten today.
    """

    if family.outcome.strip():
        return family.outcome.strip()
    description = family.description.strip()
    if not description or "\n" in description or description.startswith("#"):
        # Multi-line or heading-prefixed text is raw README markdown, not a lede; the
        # template renders plain text, so it would leak the markers verbatim.
        return ""
    if description.casefold() == family.title.strip().casefold():
        return ""
    return description


def family_docs_path(family: Course) -> str:
    """Return the family's docs section as a relative site path, or nothing.

    ``Course.docs_url`` is stored as the absolute same-site URL the curriculum
    importer read from the course repository; the family page links same-site
    destinations with a relative path, never an absolute host or a new tab. A
    stored URL can drift from the synced docs tree (a page renamed or removed
    upstream), so this only returns the path when the docs projection still
    publishes that exact page -- a family with no ``docs_url`` (``ml-zoomcamp``
    today) or a stale one renders no docs link rather than a dead one.
    """

    docs_url = family.docs_url.strip()
    if not docs_url:
        return ""
    parsed = urlsplit(docs_url)
    if parsed.netloc and parsed.netloc != "datatalks.club":
        return ""
    path = parsed.path
    if not path.startswith("/docs/") or docs_page(path) is None:
        return ""
    return path.rstrip("/")


#: The general Zoomcamp logistics pages the family landing links for every
#: family, in reading order: the logistics guide home plus its most-asked
#: leaves (homework, project, peer review, certificates, learning in
#: public, Slack, asking questions), closed by the guide's quick lookup.
#: Each pair renders only while the docs tree still publishes that path, so
#: a renamed page drops its link instead of 404ing.  Labels are site-wide
#: vocabulary, never per-course copy.
FAMILY_GENERAL_DOCS_LINKS = (
    ("How Zoomcamps work", "/docs/courses/zoomcamp-logistics"),
    ("Homework", "/docs/courses/zoomcamp-logistics/homework"),
    ("Final project", "/docs/courses/zoomcamp-logistics/project"),
    ("Peer review", "/docs/courses/zoomcamp-logistics/peer-review"),
    ("Certificates", "/docs/courses/zoomcamp-logistics/certification"),
    ("Learning in public", "/docs/courses/zoomcamp-logistics/learning-in-public"),
    ("Slack", "/docs/courses/zoomcamp-logistics/slack"),
    ("Asking questions", "/docs/courses/zoomcamp-logistics/asking-questions"),
    ("Quick lookup", "/docs/courses/zoomcamp-logistics/quick-lookup"),
)


def family_general_docs_links() -> tuple[dict[str, Any], ...]:
    """The general links for the family landing's docs hub.

    The logistics pages that still resolve, closed by the FAQ hub (a route,
    not a docs page, so it is not filtered through the docs tree).
    """

    links = [
        {"title": title, "url": path, "external": False}
        for title, path in FAMILY_GENERAL_DOCS_LINKS
        if docs_page(path) is not None
    ]
    links.append({"title": "FAQ hub", "url": reverse("faq-home"), "external": False})
    return tuple(links)


def family_course_docs_links(
    family: Course,
    *,
    faq_url: str,
    front_cohort: Cohort | None,
    has_learner_projects: bool,
    materials_url: str,
) -> tuple[dict[str, Any], ...]:
    """This course's own pages for the family landing's docs hub.

    Every entry is data the course already carries, and each renders only
    when it exists for this course: its FAQ (the per-course home at
    ``/courses/<slug>/faq`` while that route exists, else the family's own
    FAQ URL), its docs guide's pages in the tree's own order and titles, its
    front cohort's leaderboard, its project submissions, its repository and
    its Slack channel.
    """

    links: list[dict[str, Any]] = []
    faq_doc = faq_course_for_family_slug(family.slug)
    if faq_doc is not None:
        try:
            url = reverse("course_faq", args=[family.slug])
        except NoReverseMatch:
            # The per-course FAQ route is still landing: fall back to the
            # preview's own link, which names the same home.
            url = faq_url
        links.append({"title": "Course FAQ", "url": url, "external": False})
    elif faq_url:
        links.append({"title": "Course FAQ", "url": faq_url, "external": True})
    guide_path = family_docs_path(family)
    if guide_path:
        for child in docs_children(guide_path):
            title = str(child.get("title") or "").strip()
            path = str(child.get("public_path") or "").strip().rstrip("/")
            if title and path:
                links.append({"title": title, "url": path, "external": False})
    if front_cohort is not None:
        links.append(
            {
                "title": "Leaderboard",
                "url": reverse(
                    "cohort_leaderboard",
                    args=[family.slug, front_cohort.identifier],
                ),
                "external": False,
            }
        )
    if has_learner_projects:
        links.append(
            {"title": "Project submissions", "url": gallery_path(family), "external": False}
        )
    repo_url = family.github_repo_url.strip()
    if not repo_url and materials_url and urlsplit(materials_url).netloc:
        repo_url = materials_url
    if repo_url:
        links.append({"title": "Course repo on GitHub", "url": repo_url, "external": True})
    channel = str((faq_doc or {}).get("slack_channel") or "").strip()
    if channel:
        links.append({"title": f"#{channel}", "url": reverse("slack"), "external": False})
    return tuple(links)


#: How many real FAQ questions the family landing page previews inline
#: before pointing to the full FAQ page for the rest.
FAMILY_FAQ_PREVIEW_LIMIT = 5

#: How many real project submissions the family landing page shows inline
#: before pointing to the full family project gallery for the rest.
FAMILY_GALLERY_PREVIEW_LIMIT = 4


def family_faq_preview(family: Course, *, limit: int = FAMILY_FAQ_PREVIEW_LIMIT) -> tuple:
    """Real FAQ questions to preview inline, and the link to the rest.

    Matches the family to its published FAQ document by slug
    (``content.faq_data.faq_course_for_family_slug``) and renders its first
    *limit* questions the same way the FAQ page itself does.  A family with no
    matching document falls back to its own legacy external FAQ link (or to
    nothing at all when it carries neither) rather than showing an empty or
    fabricated preview.
    """

    course = faq_course_for_family_slug(family.slug)
    if course is None:
        return (), family.faq_document_url
    questions = rendered_faq_preview_questions(course["slug"], limit)
    if not questions:
        return (), family.faq_document_url
    rows = tuple(
        {
            "id": question["id"],
            "question": faq_question_without_section_label(
                question["question"], section_title(section)
            ),
            "answer_html": question["answer_html"],
            "answer_text": question["answer_text"],
        }
        for question, section in questions
    )
    return rows, course["public_path"]


def section_title(section: dict) -> str:
    return str(section.get("title") or section.get("name") or "")


# FAQ sources file a question under a category by prefixing it: "Course: When
# does the course start?", "Course - Can I still join?".  Inside the FAQ
# document the prefix sorts the questions; previewed on a course's own landing
# page under one heading it only repeats the section the question came from.
_FAQ_CATEGORY_PREFIX = re.compile(r"^\s*([A-Z][\w&/ ]{0,30}?)\s*(?::|\s-\s)\s*(?=\S)")


def faq_question_without_section_label(question: str, section: str) -> str:
    """Drop a question's category prefix when its section already names it.

    The prefix is removed only when its words appear in the question's own
    section title ("Course" inside "General Course-Related Questions"); a
    prefix that adds information ("Leaderboard: ...") is kept.
    """

    match = _FAQ_CATEGORY_PREFIX.match(question)
    if not match:
        return question
    label = match.group(1).strip().casefold()
    if not label or label not in section.casefold():
        return question
    remainder = question[match.end() :]
    return remainder[:1].upper() + remainder[1:]


def _running_enrollment_cohort(user, family: Course, today, *, cohorts=()) -> Cohort | None:
    """The reader's newest published cohort of this family that is running now.

    ``cohorts`` are the family's public rows to resolve the learner's
    enrollment against; the returned row is always public, never a snapshot.
    """

    from courses.services.learner_state import learner_value_active

    if not learner_value_active():
        from courses.services.viewer_state import viewer_enrollments

        return next(
            (
                enrollment.course
                for enrollment in viewer_enrollments(user)
                if enrollment.course.course_id == family.pk
                and enrollment.course.visible
                and cohort_is_running(enrollment.course, today)
            ),
            None,
        )
    from courses.services.learner_state import learner_enrollments

    enrolled_ids = {
        enrollment.course_id
        for enrollment in learner_enrollments(user)
        if enrollment.family_id == family.pk
        and enrollment.visible
        and _snapshot_is_running(enrollment, today)
    }
    if not enrolled_ids:
        return None
    return next((cohort for cohort in cohorts if cohort.pk in enrolled_ids), None)


def _snapshot_is_running(enrollment, today) -> bool:
    """``cohort_is_running`` over a snapshot's own fields (same rule, no row)."""

    if enrollment.finished:
        return False
    if enrollment.delivery_mode == DeliveryMode.SELF_PACED.value:
        return True
    if enrollment.start_date is None or enrollment.start_date > today:
        return False
    return enrollment.end_date is None or enrollment.end_date >= today


def _family_offer_registration(
    user,
    *,
    campaign: RegistrationCampaign | None,
    offered_cohort: Cohort | None,
    cohorts: list[Cohort],
    today,
) -> CourseRegistration | None:
    """The reader's registration in the family's campaign for the cohort on offer.

    One bound to the offered cohort or to the cohort the campaign promotes (which
    may be unpublished), or an unbound waiting-list registration.  A campaign
    outlives its editions and keeps one row per address, so an unbound row only
    counts when it was made after the family's latest cohort started -- a
    registration from before that was for that cohort.
    """

    if campaign is None:
        return None
    from courses.services.learner_state import learner_value_active

    if learner_value_active():
        from courses.services.learner_state import learner_registrations

        rows = learner_registrations(user)
    else:
        from courses.services.viewer_state import viewer_registrations

        rows = viewer_registrations(user)
    campaign_rows = [row for row in rows if row.campaign_id == campaign.pk]
    if not campaign_rows:
        return None
    bound_ids = {
        cohort_id
        for cohort_id in (
            offered_cohort.pk if offered_cohort is not None else None,
            campaign.current_course_id,
        )
        if cohort_id is not None
    }
    if bound_ids:
        for row in campaign_rows:
            if row.course_id in bound_ids:
                return row
    latest_start = max(
        (
            cohort.start_date
            for cohort in cohorts
            if cohort.start_date is not None and cohort.start_date <= today
        ),
        default=None,
    )
    for row in campaign_rows:
        if row.course_id is not None:
            continue
        if latest_start is None or timezone.localdate(row.created_at) >= latest_start:
            return row
    return None


def _enrolled_in(user, cohort: Cohort | None) -> bool:
    if cohort is None:
        return False
    from courses.services.learner_state import learner_value_active

    if not learner_value_active():
        from courses.services.viewer_state import viewer_enrollments

        return any(enrollment.course_id == cohort.pk for enrollment in viewer_enrollments(user))
    from courses.services.learner_state import learner_enrollments

    return any(enrollment.course_id == cohort.pk for enrollment in learner_enrollments(user))


def repository_name(name: str) -> str:
    """A repository name with zero-width breaks so a long one can wrap.

    A long name has no spaces to wrap at, so a zero-width break after each
    "-" or "_" lets it wrap there rather than mid-word.
    """

    return name.replace("-", "-\u200b").replace("_", "_\u200b")


#: The family landing's viewer-independent reads live in the shared cache
#: (Redis in production): at a few requests a minute spread over every
#: Gunicorn worker on both replicas, a per-process cache was cold for almost
#: every request.  A model write invalidates every worker at once, so the TTL
#: only bounds bulk writes that send no ``post_save``.
_FAMILY_SHARED_TTL_SECONDS = 300.0

_FAMILY_ROW_CACHE: SharedTTLCache[tuple[str, tuple[str, ...]], Course | None] = SharedTTLCache(
    "courses.family_row",
    ttl_seconds=_FAMILY_SHARED_TTL_SECONDS,
    invalidated_by_labels=frozenset({"courses.course", "courses.cohort"}),
)
_FAMILY_PROJECT_ROWS_CACHE: SharedTTLCache[
    tuple[tuple[int, ...], tuple[str, ...]], list[Project]
] = SharedTTLCache(
    "courses.family_project_rows",
    ttl_seconds=_FAMILY_SHARED_TTL_SECONDS,
    invalidated_by_labels=frozenset({"courses.project", "courses.cohort"}),
)
_FAMILY_CURRICULUM_CACHE: SharedTTLCache[
    tuple[int, int | None, tuple[str, ...]],
    tuple[list[SharedModule], dict[int, CohortSharedModule]],
] = SharedTTLCache(
    "courses.family_curriculum",
    ttl_seconds=_FAMILY_SHARED_TTL_SECONDS,
    invalidated_by_labels=frozenset(
        {
            "courses.sharedcurriculum",
            "courses.sharedmodule",
            "courses.cohortsharedmodule",
            "courses.homework",
            "courses.course",
            "courses.cohort",
        }
    ),
)
# Eligibility is global. Cold family previews otherwise each transfer the
# same thousands of repository keys, sorted by a model default we never use.
_SHOWCASE_KEYS: SharedTTLCache[tuple[str, ...], frozenset[str]] = SharedTTLCache(
    "courses.showcase_keys",
    ttl_seconds=60,
    invalidated_by_labels=frozenset({"courses.projectrepoenrichment"}),
)


def _showcase_keys() -> frozenset[str]:
    return _SHOWCASE_KEYS.get_or_compute(
        _savepoint_scope(),
        lambda: frozenset(
            ProjectRepoEnrichment.objects.filter(showcase_ok=True)
            .order_by()
            .values_list("repo_lower", flat=True)
        ),
    )


_GALLERY_PREVIEW_CACHE: SharedTTLCache[
    tuple[int, str, tuple[str, ...]], tuple[int, list[ProjectSubmission]]
] = SharedTTLCache(
    "courses.family_gallery_preview",
    ttl_seconds=_FAMILY_SHARED_TTL_SECONDS,
    invalidated_by_labels=frozenset(
        {
            "courses.projectsubmission",
            "courses.projectrepoenrichment",
            "courses.project",
            "courses.cohort",
            "courses.enrollment",
        }
    ),
)
_ENROLLMENT_COUNTS_CACHE: SharedTTLCache[tuple[int, tuple[str, ...]], tuple[int, int]] = (
    SharedTTLCache(
        "courses.family_enrollment_counts",
        ttl_seconds=_FAMILY_SHARED_TTL_SECONDS,
        invalidated_by_labels=frozenset({"courses.enrollment", "courses.cohort"}),
    )
)
_FAMILY_STORIES_CACHE: SharedTTLCache[tuple[int, tuple[str, ...]], list] = SharedTTLCache(
    "courses.family_stories",
    ttl_seconds=_FAMILY_SHARED_TTL_SECONDS,
    invalidated_by_labels=frozenset({"courses.testimonial"}),
)


def _savepoint_scope() -> tuple[str, ...]:
    savepoints = getattr(connection, "savepoint_ids", None)
    return tuple(savepoints) if savepoints else ()


#: How many of the newest eligible projects the weekly showcase rotates through.
FAMILY_SHOWCASE_POOL = 24


def showcase_pick(eligible: list, *, seed: str, limit: int = FAMILY_GALLERY_PREVIEW_LIMIT):
    """A deterministic weekly pick of ``limit`` from the first ``FAMILY_SHOWCASE_POOL``.

    ``eligible`` comes newest cohort first; the pick keeps that order, so the
    newest work still leads the cards. The same seed (family and ISO week)
    always picks the same cards.
    """

    pool = eligible[:FAMILY_SHOWCASE_POOL]
    if len(pool) <= limit:
        return list(pool)
    chosen = set(random.Random(seed).sample(range(len(pool)), limit))
    return [item for index, item in enumerate(pool) if index in chosen]


def _family_gallery_preview(
    family: Course,
    cohorts: list[Cohort],
) -> tuple[int, list[ProjectSubmission]]:
    """Return ``(submission_count, showcase_submissions)`` for the landing page.

    The showcase only shows work that reads well on a card: a passed
    submission whose repository is still live and whose enrichment the import
    marked ``showcase_ok`` (high confidence, not coursework, a validated title
    and summary). One card per learner and per repository, highest
    ``project_score`` first (breaking ties by newest cohort and recency), with
    a deterministic weekly rotation (seeded by the ISO week) among projects
    tied at the cutoff score within ``FAMILY_SHOWCASE_POOL``. Fewer eligible
    projects show fewer cards; nothing else fills the gap.
    """

    cohort_ids = [cohort.pk for cohort in cohorts]
    if not cohort_ids:
        return (0, [])
    iso_year, iso_week, _ = timezone.localdate().isocalendar()
    seed = f"{family.pk}:{iso_year}-W{iso_week:02d}"

    def _compute() -> tuple[int, list[ProjectSubmission]]:
        from urllib.parse import urlencode

        from courses.models.project import UNAVAILABLE_REPO_STATUSES
        from courses.services import project_gallery_facets
        from courses.services.project_facets import scope_for_family

        base_qs = ProjectSubmission.objects.filter(
            project__course_id__in=cohort_ids,
            volunteer_review_only=False,
        )
        submission_count = base_qs.count()
        if not submission_count:
            return (0, [])

        showcase_repos = _showcase_keys()
        if not showcase_repos:
            return (submission_count, [])
        candidates = (
            base_qs.filter(passed=True)
            .exclude(repo_status__in=UNAVAILABLE_REPO_STATUSES)
            .values_list("pk", "github_link", "enrollment__student_id", "project_score")
            .order_by(
                "-project_score",
                "-project__course__year",
                "-project__course_id",
                "-submitted_at",
                "-pk",
            )
        )
        eligible: list[tuple[int, int]] = []
        seen_learners: set[int] = set()
        seen_repos: set[str] = set()
        for pk, github_link, student_id, score in candidates.iterator():
            # A folder submission is showcased on its own folder row, never
            # on the row of the repository around it.
            slug = project_key(github_link)
            if slug not in showcase_repos or slug in seen_repos or student_id in seen_learners:
                continue
            seen_repos.add(slug)
            seen_learners.add(student_id)
            eligible.append((pk, score))
            if len(eligible) >= FAMILY_SHOWCASE_POOL:
                break
        if len(eligible) <= FAMILY_GALLERY_PREVIEW_LIMIT:
            picked = [pk for pk, _score in eligible]
        else:
            cutoff_score = eligible[FAMILY_GALLERY_PREVIEW_LIMIT - 1][1]
            guaranteed = [pk for pk, score in eligible if score > cutoff_score]
            remaining = FAMILY_GALLERY_PREVIEW_LIMIT - len(guaranteed)
            tied = [pk for pk, score in eligible if score == cutoff_score]
            picked = guaranteed + showcase_pick(tied, seed=seed, limit=remaining)
        by_pk = {
            submission.pk: submission
            for submission in ProjectSubmission.objects.filter(pk__in=picked).select_related(
                "project", "project__course", "enrollment"
            )
        }
        gallery_submissions = [by_pk[pk] for pk in picked if pk in by_pk]
        decorate_gallery_rows(gallery_submissions, family)
        projects_url = reverse("all_projects")
        family_scope = scope_for_family(family.slug)
        for submission in gallery_submissions:
            # The card names the repository itself -- not the host, the
            # owner (the byline names the learner) or a /tree/<branch> path:
            # decorate_gallery_rows reads the name from the owner/name slug.
            submission.repository_label = repository_name(submission.repository_name)
            submission.landing_facet_links = [
                {
                    "label": label,
                    "url": f"{projects_url}?{urlencode({'course': family.slug, key: value})}",
                }
                for key, value, label in getattr(submission, "facet_chip_items", ())[:3]
                if project_gallery_facets.valid_value(key, value, family_scope)
            ]
        return (submission_count, gallery_submissions)

    return _GALLERY_PREVIEW_CACHE.get_or_compute(
        (family.pk, seed, _savepoint_scope()),
        _compute,
    )


def _family_enrollment_counts(family: Course, cohort_ids: list[int]) -> tuple[int, int]:
    """Return ``(enrolled_count, certificate_count)`` in one aggregate query."""

    if not cohort_ids:
        return (0, 0)

    def _compute() -> tuple[int, int]:
        agg = Enrollment.objects.filter(course_id__in=cohort_ids).aggregate(
            enrolled=Count("id"),
            certified=Count(
                "id",
                filter=Q(certificate_url__isnull=False) & ~Q(certificate_url=""),
            ),
        )
        return (int(agg["enrolled"] or 0), int(agg["certified"] or 0))

    return _ENROLLMENT_COUNTS_CACHE.get_or_compute(
        (family.pk, _savepoint_scope()),
        _compute,
    )


#: Every cohort's last graded deadline, the family state's one date read.
_FAMILY_DEADLINES_CACHE: SharedTTLCache[tuple[tuple[int, ...], tuple[str, ...]], dict[int, Any]] = (
    SharedTTLCache(
        "courses.family_last_deadlines",
        ttl_seconds=_FAMILY_SHARED_TTL_SECONDS,
        invalidated_by_labels=frozenset({"courses.homework", "courses.project", "courses.cohort"}),
    )
)


def _family_last_deadlines(cohort_ids: list[int]) -> dict[int, Any]:
    key = tuple(sorted(set(cohort_ids)))
    return _FAMILY_DEADLINES_CACHE.get_or_compute(
        (key, _savepoint_scope()), lambda: cohort_last_deadlines(key)
    )


def _family_curriculum(
    family: Course, front_cohort: Cohort | None
) -> tuple[list[SharedModule], dict[int, CohortSharedModule]]:
    """The family's published shared modules and the front cohort's placements of them."""

    shared_modules = list(
        SharedModule.objects.filter(
            curriculum__course=family,
            published=True,
            retired_at__isnull=True,
        ).order_by("position", "id")
    )
    placements_by_module_id = (
        {
            placement.shared_module_id: placement
            for placement in CohortSharedModule.objects.filter(
                cohort=front_cohort, shared_module__in=shared_modules
            ).select_related("terminal_homework")
        }
        if shared_modules and front_cohort
        else {}
    )
    return shared_modules, placements_by_module_id


def _family_program_inputs(
    family: Course,
    *,
    front_cohort: Cohort | None,
    schedule_cohort: Cohort | None,
    shared_modules: list,
    placements_by_module_id: dict,
    syllabus_units: list,
    unit_due_dates: list,
    syllabus_rows,
    projects_by_cohort: dict,
    campaign_markdown: str = "",
) -> tuple[list[ProgramUnit], list[ProgramUnit], tuple]:
    """The modules, stray homework and projects of the "Program and schedule" list.

    Each module's deadline is joined by record, never by title: a shared
    module takes the terminal homework of the schedule cohort's own placement
    of it; a family without shared modules lists that cohort's homework, each
    the module itself.  A homework of the schedule cohort no placement claims
    is its own unnumbered row.  The projects are that cohort's, one row per
    project with its attempts.  Without a schedule cohort the list is the
    front cohort's program (its dates only order the rows; none is shown).
    """

    if schedule_cohort is None:
        modules = [
            ProgramUnit(
                title=row.title,
                summary=row.summary,
                slug=row.slug,
                url=row.url if shared_modules else "",
                due=due,
                # The syllabus row's index is the module's own number.
                number=str(int(row.index)) if row.index.isdigit() else "",
            )
            for row, due in zip(
                (row for row in syllabus_rows if not row.is_project), unit_due_dates, strict=True
            )
        ]
        return modules, [], tuple(row for row in syllabus_rows if row.is_project)

    # A homework the course team still marks "[DRAFT]" in its title is a
    # placeholder, not a published deadline.
    if not shared_modules and front_cohort is not None and schedule_cohort.pk == front_cohort.pk:
        homeworks = list(syllabus_units)
    else:
        homeworks = list(homework_rows_for_cohort(schedule_cohort))
    homeworks = [hw for hw in homeworks if "[draft]" not in (hw.title or "").lower()]
    if shared_modules:
        placements = (
            placements_by_module_id
            if front_cohort is not None and schedule_cohort.pk == front_cohort.pk
            else _family_curriculum(family, schedule_cohort)[1]
        )
        claimed: set[int] = set()
        modules = []
        # A module with no homework still says when it runs, from the
        # campaign's dated "Module N: ..." line, within the cohort's own span.
        spans = {
            number: (first, last)
            for number, (first, last) in module_teaching_spans(campaign_markdown).items()
            if schedule_cohort.start_date
            and first >= schedule_cohort.start_date
            and (schedule_cohort.end_date is None or last <= schedule_cohort.end_date)
        }
        for position, module in enumerate(shared_modules, start=1):
            placement = placements.get(module.pk)
            homework = (
                placement.terminal_homework
                if placement is not None and placement.terminal_homework_id
                else None
            )
            if homework is not None:
                claimed.add(homework.pk)
            # A module whose homework is not written yet still has its planned
            # deadline on the placement (cohort.yaml ``due_at``, owner t4431u).
            planned_due = (
                placement.homework_due_at if homework is None and placement is not None else None
            )
            unit = family_syllabus_rows([module])[0]
            number = module_number(module.slug, position)
            span = spans.get(number) if homework is None and planned_due is None else None
            modules.append(
                ProgramUnit(
                    title=unit.title,
                    summary=unit.summary,
                    slug=module.slug,
                    url=reverse("shared_module", args=[family.slug, module.slug]),
                    due=homework.due_date if homework is not None else planned_due,
                    number=str(number),
                    countdown_active=planned_due is not None
                    or bool(
                        homework is not None
                        and homework.state != HomeworkState.CLOSED.value
                        and not (
                            homework.is_scored()
                            if callable(homework.is_scored)
                            else bool(homework.is_scored)
                        )
                    ),
                    span=span,
                )
            )
        unclaimed = [homework for homework in homeworks if homework.pk not in claimed]
        with_questions = set(
            Question.objects.filter(homework__in=unclaimed).values_list("homework_id", flat=True)
        )
        extra = [
            ProgramUnit(
                title=row.title,
                summary=row.summary,
                slug=homework.slug,
                due=homework.due_date,
                # An empty closed shell has no deadline to meet.
                show_due=not (
                    homework.state == HomeworkState.CLOSED.value
                    and homework.pk not in with_questions
                ),
                countdown_active=(
                    homework.state != HomeworkState.CLOSED.value
                    and not (
                        homework.is_scored()
                        if callable(homework.is_scored)
                        else bool(homework.is_scored)
                    )
                ),
            )
            for homework in unclaimed
            for row in family_syllabus_rows([homework])
        ]
    else:
        # The public overview carries no links into a cohort's LMS pages.
        modules = [
            ProgramUnit(
                title=row.title,
                summary=row.summary,
                slug=homework.slug,
                due=homework.due_date,
                countdown_active=(
                    homework.state != HomeworkState.CLOSED.value
                    and not (
                        homework.is_scored()
                        if callable(homework.is_scored)
                        else bool(homework.is_scored)
                    )
                ),
            )
            for homework in homeworks
            for row in family_syllabus_rows([homework])
        ]
        extra = []

    projects = projects_by_cohort.get(schedule_cohort.pk)
    if projects is None:
        projects = list(
            Project.objects.filter(course=schedule_cohort).only(
                "title",
                "slug",
                "description",
                "instructions_url",
                "submission_due_date",
                "peer_review_due_date",
            )
        )
    project_rows = merge_syllabus_rows_with_projects(
        (),
        [],
        projects,
        [
            reverse(
                "cohort_project",
                kwargs={
                    "course_slug": family.slug,
                    "cohort_identifier": schedule_cohort.identifier,
                    "project_slug": project.slug,
                },
            )
            for project in projects
        ],
        include_external_brief_url=schedule_cohort.curriculum_format == CurriculumFormat.LEGACY,
    )
    return modules, extra, project_rows


#: The family landing's public context and rendered chapters live this long in
#: the shared tier.  A content write orphans them at once (generation bump);
#: the TTL bounds the registration and enrollment counts, which move with
#: count-only writes, to the anonymous page's own count freshness.
_FAMILY_PUBLIC_TTL_SECONDS = COUNT_FRESHNESS_SECONDS
_FAMILY_PUBLIC_FAMILIES = (
    COURSE_CATALOGUE_FAMILY,
    COURSES_FAMILY,
    KNOWLEDGE_BASE_FAMILY,
    CONTENT_FAMILY,
    PROJECT_GALLERY_FAMILY,
)

#: Public context keys the per-viewer half reads; never rendered as such.
_VIEWER_INPUTS = "_family_viewer_inputs"


@dataclass(frozen=True)
class _FamilyViewerInputs:
    """The public facts the per-viewer primary action and wall are decided from."""

    registration_cohort: Cohort | None
    offered_cohort: Cohort | None
    cohorts: list[Cohort]
    #: The family's state when it draws the state-driven hero and actions;
    #: ``None`` for an application course, which keeps its curated hero.
    course_state: FamilyCourseState | None = None
    #: Active campaigns, curated cross-sell campaign IDs, and approval signup
    #: count already computed inside ``_family_public_context`` so the
    #: registration panel and cross-sell suggestions never miss on 60 s keys or
    #: touch a page manifest on signed-in requests.
    active_campaigns: tuple[RegistrationCampaign, ...] | None = None
    curated_campaign_ids: frozenset[int] = frozenset()
    approval_registration_count: int = 0


def _seed_family_request_caches(
    campaign: RegistrationCampaign | None,
    inputs: _FamilyViewerInputs,
) -> None:
    """Seed request memo with active campaigns, curated cross-sell IDs, and panel count."""

    from core import shared_public_cache as spc
    from core.request_cache import current_memo, on_request_end

    memo = current_memo()
    if memo is None:
        return
    if inputs.active_campaigns is not None:
        memo.setdefault("courses.all_active_campaigns", list(inputs.active_campaigns))
    if campaign is None or not spc._enabled():
        return
    state = memo.get(spc._PREFETCH_MEMO_KEY)
    if not isinstance(state, spc._Prefetch):
        state = spc._Prefetch(None)
        memo[spc._PREFETCH_MEMO_KEY] = state
        on_request_end(spc._PREFETCH_MEMO_KEY, lambda: spc._flush(spc._backend(), state))

    from courses.services import cross_sell
    from courses.views import registration_panel

    curated_key = spc._resolve(
        spc._key_template(
            "cross-sell-curated-campaign-ids",
            (campaign.pk,),
            "",
            cross_sell._curated_campaign_ids,
            spc.COURSE_FAMILIES,
            spc.COURSE_FAMILIES,
        )
    )
    if curated_key is not None and curated_key not in state.values:
        state.values[curated_key] = set(inputs.curated_campaign_ids)

    if campaign.current_course_id is not None:
        count_key = spc._resolve(
            spc._key_template(
                "registration-panel-campaign-count",
                (campaign.pk, campaign.current_course_id),
                "",
                registration_panel._approval_registration_count,
                spc.COURSE_FAMILIES,
                spc.COURSE_FAMILIES,
            )
        )
        if count_key is not None and count_key not in state.values:
            state.values[count_key] = inputs.approval_registration_count


def course_family_request_context(course_slug: str, user: Any, path: str) -> dict | None:
    """Resolve and render context for a real family before the edition fallback."""

    today = timezone.localdate()
    key = _family_public_key(course_slug, today, path)
    public, pending_learner = _batch_family_default_reads(
        course_slug, _savepoint_scope(), user, key
    )
    if public is None:
        try:
            family = course_family_page_data(course_slug)
        except Http404:
            return None
    else:
        family = public["course_family"]
    if pending_learner is not None:
        _seed_or_build_family_learner_state(user, pending_learner)
    if public is None:
        public = _build_and_store_family_public(family, today, path, key)
    else:
        from core.shared_public_cache import _note

        _note("hit")
    return _family_context_for_viewer(family, public, user, today)


def course_family_page_context(family: Course, user, *, path: str = "") -> dict:
    """Warm the shared family context without reading a viewer's state into it."""

    today = timezone.localdate()
    page_path = path or reverse("course_family", kwargs={"course_slug": family.slug})
    key = _family_public_key(family.slug, today, page_path)
    public = _family_public_from_entry(
        SharedTTLCache._backend().get(key) if key else None,
        getattr(_FAMILY_ROW_CACHE._local, "last_generation", ""),
    )
    if public is None:
        public = _build_and_store_family_public(family, today, page_path, key)
    return _family_context_for_viewer(family, public, user, today)


def _family_context_for_viewer(family: Course, public: dict, user: Any, today) -> dict:
    inputs: _FamilyViewerInputs = public[_VIEWER_INPUTS]
    _seed_family_request_caches(public["family_registration"].campaign, inputs)
    context = {key: value for key, value in public.items() if key != _VIEWER_INPUTS}
    context.update(_family_viewer_context(family, context, inputs, user, today))
    action = context.get("family_action")
    if (
        context.get("family_state_driven")
        and action is not None
        and action.kind in (REGISTERED, APPLICATION)
    ):
        # A reader with a status sees it in place of the state's sentence; the
        # meta line then leads with the date the sentence carried.
        context["family_hero"] = dataclasses.replace(
            context["family_hero"],
            state_title="",
            state_line=context["family_dated_state_line"],
        )
    return context


def _family_public_key(slug: str, today, path: str) -> str | None:
    from core.shared_public_cache import _enabled, shared_public_key

    if not _enabled():
        return None
    # Keep the existing public generation and day boundary, with the payload
    # in the default cache so it can ride the same MGET as the viewer state.
    return shared_public_key(
        "course-family-page",
        (slug, path, _savepoint_scope()),
        today.isoformat(),
        _family_public_context,
        _FAMILY_PUBLIC_FAMILIES,
    )


def _family_public_from_entry(entry: Any, row_generation: str) -> dict | None:
    # The row cache invalidates a hide or cohort edit immediately, before
    # the public-page generation turns over at commit.
    if isinstance(entry, tuple) and len(entry) == 2 and entry[0] == row_generation:
        return entry[1]  # type: ignore[no-any-return]
    return None


def _build_and_store_family_public(family: Course, today, path: str, key: str | None) -> dict:
    from core.shared_public_cache import _audited_build, _note, _store

    row_generation = getattr(_FAMILY_ROW_CACHE._local, "last_generation", "")
    if key is not None:
        _note("miss")
    public = _audited_build(
        "course-family-page",
        lambda: _family_public_context(family, today, path),
        _FAMILY_PUBLIC_FAMILIES,
    )
    if key is not None:
        _store(
            SharedTTLCache._backend(),
            None,
            key,
            (row_generation, public),
            _FAMILY_PUBLIC_TTL_SECONDS,
        )
    return public


def refresh_course_family_public_entries() -> list[str]:
    """Rebuild every visible family landing's shared public half; return the page paths.

    Run by the background refresher (``core.public_page_refresh``) every
    couple of minutes, well inside ``_FAMILY_PUBLIC_TTL_SECONDS``, so neither
    a signed-in request nor an anonymous page-cache miss ever builds the
    public half itself: on 8 Dec 2026 such cold builds cost 12-15 statements
    and 150-830 ms CPU each and made up the route's anonymous p95 (intake
    8b1768de).  The builder is the request path's own builder, with no reader.
    """

    from core.request_cache import bind_request_memo, reset_request_memo

    paths: list[str] = []
    slugs = list(
        Course.objects.filter(visible=True).order_by("slug").values_list("slug", flat=True)
    )
    for slug in slugs:
        token = bind_request_memo()
        try:
            family = course_family_page_data(slug)
            today = timezone.localdate(timezone.now())
            page_path = reverse("course_family", kwargs={"course_slug": family.slug})
            key = _family_public_key(slug, today, page_path)
            if key is not None:
                _build_and_store_family_public(family, today, page_path, key)
            paths.append(page_path)
        except Exception:
            logger.warning("course_family_refresh_failed slug=%s", slug, exc_info=True)
        finally:
            reset_request_memo(token)
    return paths


def _certificate_line(cohort: Cohort | None) -> str:
    """The cohort card's certificate bullet, from the cohort's own pass rule."""

    count = getattr(cohort, "min_projects_to_pass", None)
    if not count:
        return ""
    if count == 1:
        return "A certificate when you pass a project"
    return f"A certificate when you pass {count} projects"


def _family_viewer_context(
    family: Course,
    public: dict,
    inputs: _FamilyViewerInputs,
    user,
    today,
) -> dict:
    """The reader's own state on the family landing: wall, primary action, signed-in flag."""

    registration: FamilyRegistration = public["family_registration"]
    registration_cohort = inputs.registration_cohort
    offered_cohort = inputs.offered_cohort
    is_authenticated = bool(getattr(user, "is_authenticated", False))
    wall = registration_wall_context(registration_cohort, user)
    offer_registration = (
        _family_offer_registration(
            user,
            campaign=registration.campaign,
            offered_cohort=offered_cohort,
            cohorts=inputs.cohorts,
            today=today,
        )
        if is_authenticated
        else None
    )
    enrolled_in_offer = is_authenticated and _enrolled_in(user, offered_cohort)
    # The application's own state, read from the reader's row whichever record
    # gates the offer (the campaign or the cohort); the cohort wall's row wins
    # where the cohort itself gates participation.  Display only: eligibility
    # stays with the wall.
    offer_application_status = (
        wall["registration_wall_status"]
        if wall["registration_wall"] and wall["registration_wall_status"]
        else application_status(
            offer_registration,
            campaign=registration.campaign,
            cohort=registration_cohort or offered_cohort,
        )
    )
    family_action = family_primary_action(
        family_slug=family.slug,
        registration_campaign=registration.campaign,
        offered_cohort=offered_cohort,
        registered_for_offer=enrolled_in_offer or offer_registration is not None,
        application_status=offer_application_status,
        enrolled_in_offer=enrolled_in_offer,
        running_cohort=(
            _running_enrollment_cohort(user, family, today, cohorts=inputs.cohorts)
            if is_authenticated
            else None
        ),
        registration_wall_blocked=wall["registration_wall_blocked"],
        enroll_cohort=public["enroll_cohort"],
        self_paced_cohort=public["self_paced_cohort"],
        materials_url=public["materials_url"],
        materials_on_platform=public["materials_on_platform"],
        course_state=inputs.course_state,
    )
    # "Start module 1" is the way in for a reader who registered for the offer
    # and was not turned away (owner, 2026-12-11: "if I already registered
    # then I can start with module 1. if I'm not why do I see it?").  The hero
    # and the self-paced card read this one flag, so they cannot disagree.
    can_start_module = (offer_registration is not None or enrolled_in_offer) and (
        offer_application_status != CourseRegistration.Status.REJECTED
    )
    return {
        "is_authenticated": is_authenticated,
        "family_action": family_action,
        "family_can_start_module": can_start_module,
        **wall,
    }


def _family_page_schema(
    family: Course, course_state: FamilyCourseState, *, heading: str, state_driven: bool
) -> dict[str, Any]:
    """What the family page publishes about itself: its description, trail and schema.

    The description is the one the ``<meta name="description">`` and the
    ``Course`` node both say.  The trail is drawn by the template and published
    as the ``BreadcrumbList``.  The ``Course`` node carries the live cohort the
    state-driven hero advertises, as a ``CourseInstance`` with its canonical
    dates (``courses/course_structured_data.py``). LLM Zoomcamp also publishes
    its course when learners can only start self-paced.
    """

    from content.public_views import _json_ld
    from courses.course_structured_data import course_entity, family_page_trail

    canonical_path = reverse("course_family", kwargs={"course_slug": family.slug})
    description = strip_tags(family_lede(family))
    is_llm_zoomcamp = family.slug == "llm-zoomcamp"
    if is_llm_zoomcamp and state_driven:
        duration = family.duration_weeks
        length = f" {duration}-week" if duration else ""
        description = f"{family.title} is a free{length} course. {description}".strip()
    values = {
        "family_description": Truncator(description).chars(180) or family.title,
        "breadcrumb_trail": family_page_trail(reverse("course_list"), heading, canonical_path),
    }
    advertised_cohort = (
        course_state.cohort if course_state.has_dates and course_state.published else None
    )
    if state_driven and (advertised_cohort is not None or is_llm_zoomcamp):
        values["structured_data"] = _json_ld(
            course_entity(
                family,
                advertised_cohort,
                url=f"{get_str_setting('site.origin.canonical')}{canonical_path}",
                description=values["family_description"],
            ),
            values["breadcrumb_trail"],
        )
    return values


def _family_public_context(family: Course, today, page_path: str) -> dict:
    """The viewer-independent family landing context, rendered chapters included.

    Built for no reader at all: project and homework rows carry no
    submissions, and nothing here may read a request, a user or a token.
    """

    user = AnonymousUser()
    visible_cohorts = visible_course_editions_for_family(family)
    visible_cohort_ids = tuple(cohort.pk for cohort in visible_cohorts)
    projects_by_cohort = projects_by_cohort_for_viewer(
        _FAMILY_PROJECT_ROWS_CACHE.get_or_compute(
            (visible_cohort_ids, _savepoint_scope()),
            lambda: project_rows_for_cohorts(visible_cohort_ids),
        ),
        visible_cohort_ids,
        user,
    )
    editions = [
        CourseFamilyEdition(
            cohort=cohort,
            projects=projects_by_cohort.get(cohort.pk, []),
        )
        for cohort in visible_cohorts
    ]
    registration: FamilyRegistration = family_registration(family, editions=visible_cohorts)
    if registration.campaign is not None:
        from courses.services.self_paced import (
            ROLLOVER_LABEL,
            ROLLOVER_LABEL_SELF_PACED_ONLY,
        )
        from courses.views.registration_form import NEXT_COHORT_DEFAULTS_ATTR

        if registration.campaign.current_course_id is not None:
            next_defaults = None
        else:
            ordered_visible = sorted(
                (cohort for cohort in visible_cohorts if cohort.visible),
                key=lambda cohort: (cohort.year, cohort.id),
                reverse=True,
            )
            is_self_paced_only = bool(
                ordered_visible and ordered_visible[0].delivery_mode == DeliveryMode.SELF_PACED
            )
            has_open_self_paced = any(
                cohort.delivery_mode == DeliveryMode.SELF_PACED and not cohort.finished
                for cohort in ordered_visible
            )
            next_defaults = (
                ROLLOVER_LABEL_SELF_PACED_ONLY if is_self_paced_only else ROLLOVER_LABEL,
                INTENT_SELF_PACED if has_open_self_paced else INTENT_NOTIFY,
            )
        setattr(registration.campaign, NEXT_COHORT_DEFAULTS_ATTR, next_defaults)
    registration_cohort = registration.cohort
    front_cohort = registration_cohort or (editions[0].cohort if editions else None)
    cohort_ids = [cohort.pk for cohort in visible_cohorts]
    current_reg_count, family_registered = public_course_and_family_registration_counts(
        registration.campaign,
        family,
        visible_cohort_ids=cohort_ids,
    )
    registered = current_reg_count.count if current_reg_count is not None else None
    self_paced_cohort = next(
        (
            edition.cohort
            for edition in editions
            if edition.cohort.delivery_mode == DeliveryMode.SELF_PACED.value
        ),
        None,
    )
    front_edition = next(
        (edition for edition in editions if edition.cohort.pk == front_cohort.pk),
        None,
    )
    front_projects = front_edition.projects if front_edition else []
    # The syllabus band reads the family's shared curriculum when an import
    # created one and the front cohort's homework list otherwise; a family with
    # neither draws no syllabus at all.
    shared_modules, placements_by_module_id = _FAMILY_CURRICULUM_CACHE.get_or_compute(
        (family.pk, front_cohort.pk if front_cohort else None, _savepoint_scope()),
        lambda: _family_curriculum(family, front_cohort),
    )
    if shared_modules:
        syllabus_units: list = shared_modules
        syllabus_urls = [
            reverse("shared_module", args=[family.slug, module.slug]) for module in shared_modules
        ]
        # A shared module carries no due date of its own -- it is shared
        # across every cohort of the family -- so the front cohort's own
        # placement (its terminal homework's real due date) stands in for
        # it when one exists, the same binding the cohort page's own
        # curriculum flow already reads (courses/services/curriculum_flow.py).
        unit_due_dates = [
            placement.terminal_homework.due_date
            if (placement := placements_by_module_id.get(module.pk))
            and placement.terminal_homework_id
            else None
            for module in shared_modules
        ]
    else:
        syllabus_units = get_homeworks_for_course(front_cohort, user) if front_cohort else []
        syllabus_urls = [
            reverse(
                "cohort_homework",
                args=[family.slug, front_cohort.identifier, homework.slug],
            )
            for homework in syllabus_units
        ]
        unit_due_dates = [getattr(unit, "due_date", None) for unit in syllabus_units]
    # A family whose curriculum has been imported (``shared_modules`` real rows)
    # keeps every visitor on the platform: the materials route opens the first
    # module page instead of sending anyone to the source repository. A family
    # that hasn't been imported yet has no module pages to send them to, so the
    # repository stays the only honest destination.
    materials_on_platform = bool(shared_modules)
    if materials_on_platform:
        materials_url = reverse(
            "shared_module",
            args=[family.slug, shared_modules[0].slug],
        )
    else:
        materials_url = family.github_repo_url or next(
            (
                edition.cohort.github_repo_url
                for edition in editions
                if edition.cohort.github_repo_url
            ),
            "",
        )
    project_cards = family_project_cards(editions)
    syllabus_rows = family_syllabus_rows(syllabus_units, urls=syllabus_urls)
    if front_projects:
        project_urls = [
            reverse(
                "cohort_project",
                kwargs={
                    "course_slug": family.slug,
                    "cohort_identifier": front_cohort.identifier,
                    "project_slug": project.slug,
                },
            )
            for project in front_projects
        ]
        syllabus_rows = merge_syllabus_rows_with_projects(
            syllabus_rows,
            unit_due_dates,
            front_projects,
            project_urls,
            include_external_brief_url=front_cohort.curriculum_format == CurriculumFormat.LEGACY,
        )
    cohorts = [edition.cohort for edition in editions]
    submission_count, gallery_submissions = _family_gallery_preview(family, cohorts)
    has_learner_projects = submission_count > 0
    # The same family-wide total the outcome strip publishes, written as the
    # journey's stage-3 proof reads it ("1,874 projects"); one count, one
    # queryset, so the two places on the page can never disagree.
    submissions_fact = (
        f"{submission_count:,} project{'' if submission_count == 1 else 's'}"
        if submission_count
        else ""
    )
    enrolled_count, certificate_count = _family_enrollment_counts(family, cohort_ids)
    since_year = min((cohort.year for cohort in cohorts), default=None)
    outcome_stats = family_outcome_stats(
        enrolled_count,
        certificate_count,
        submission_count,
        since_year,
        registration_count=(family_registered.count if family_registered else None),
        cohort_count=len(cohorts),
    )
    transformation = family.progression if len(family.progression) == 3 else []
    certificate_cohort = (
        front_cohort
        if front_cohort
        and front_cohort.delivery_mode == DeliveryMode.LIVE
        and not front_cohort.finished
        and (not front_cohort.end_date or front_cohort.end_date >= today)
        and front_projects
        else None
    )
    description = family.description.strip()
    # Preserve curated learning notes without exposing a raw README as hero copy.
    overview = (
        description
        if description
        and not description.startswith("#")
        and description.casefold()
        not in {family.title.strip().casefold(), family_lede(family).casefold()}
        else ""
    )
    # The source text is hard-wrapped at its own column; a single newline is
    # a wrap, not a break, so only a blank line starts a new paragraph.
    overview = re.sub(r"(?<!\n)\n(?!\n)", " ", overview)
    current_edition_row, previous_edition_rows = split_current_edition(
        family_edition_rows(
            editions,
            registration_cohort,
            today,
        )
    )
    family_faq_questions, family_faq_url = family_faq_preview(family)
    first_module_row = next(
        (row for row in syllabus_rows if not row.is_project),
        None,
    )
    # No open campaign, but a cohort to join: registering is enrolling in it,
    # which is what tracks a learner's progress (the owner's flow: register
    # first, then start module 1).  Only where the curriculum is on the
    # platform: a GitHub-only family has nothing here to track.  Self-paced
    # and approval-walled cohorts keep their own routes.
    enroll_cohort = (
        front_cohort
        if registration.campaign is None
        and materials_on_platform
        and front_cohort is not None
        and self_paced_cohort is None
        and not front_cohort.requires_registration_approval
        else None
    )
    next_cohort = upcoming_cohort(cohorts, today)
    # The published cohort a registration is for: the edition the campaign
    # promotes, else the upcoming edition the family's campaign collects
    # registrations for.  None with a campaign is an unpublished or
    # unannounced cohort -- the campaign still registers, as "the next cohort".
    offered_cohort = registration_cohort or next_cohort
    # When the next cohort starts: the upcoming edition, or the edition a
    # campaign promotes while its start is still ahead.
    hero_next_cohort = next_cohort or (
        registration_cohort
        if registration_cohort is not None
        and registration_cohort.start_date
        and registration_cohort.start_date >= today
        else None
    )
    running_front_cohort = (
        front_cohort
        if front_cohort is not None
        and front_cohort.delivery_mode == DeliveryMode.LIVE.value
        and cohort_is_running(front_cohort, today)
        else None
    )
    campaign = registration.campaign
    approval = bool(
        (campaign is not None and campaign_asks_application(campaign))
        or (registration_cohort is not None and registration_cohort.requires_registration_approval)
    )
    # What the catalogue's common "Can I join after a cohort starts?"
    # (courses/_common_faq_items.html) may say here.  Its answer promises plain
    # late registration; a cohort behind the approval wall is joined through
    # its application instead.  While an application campaign is open the
    # answer says so; once it has closed the question is not asked, so the
    # page never promises a late joining nobody can apply for (owner, intake
    # f23cd3c7).  The wall belongs to the cohort, so it outlives its campaign.
    applications_open = campaign is not None and approval
    applications_closed = not applications_open and any(
        cohort is not None and cohort.requires_registration_approval
        for cohort in (registration_cohort, front_cohort)
    )
    # The family's one state today (courses/course_state.py): running,
    # announced, between cohorts or self-paced only.  The hero, its actions,
    # the join cards, the registration heading, the title and the h1 read it.
    # An application course keeps its curated hero, actions and title (owner,
    # 2026-12-09: Production AI Agents for Generative Media stays as it is).
    course_state = family_course_state(
        visible_cohorts,
        today,
        last_deadlines=_family_last_deadlines(
            [cohort.pk for cohort in visible_cohorts]
            + ([campaign.current_course_id] if campaign and campaign.current_course_id else [])
        ),
        # A campaign may promote an edition before it is published: it can
        # announce the next cohort, never name it.
        extra_cohort=registration_cohort
        or (campaign.current_course if campaign is not None else None),
    )
    if applications_closed and course_state.is_running:
        course_state = dataclasses.replace(course_state, applications_closed=True)
    if (
        family.newsletter_offer_id
        and course_state.is_running
        and offers_next_cohort_choice(campaign)
    ):
        # A continuing cohort can still have graded work after its signup campaign
        # has moved to notification for the next edition.
        course_state = dataclasses.replace(course_state, registration_closed=True)
    state_driven = not approval
    if state_driven:
        # The hero line carries the date; the quiet line under the actions
        # keeps the length, the weekly time and the price.
        meta = {
            # The family's length from its modules and projects to pass
            # (``Course.duration_weeks``), the number every surface says.
            "duration_weeks": family.duration_weeks,
            "hours_per_week": family.catalog_hours_per_week,
            "registered": registered if campaign is not None else None,
        }
        # The state's sentence carries the date; a reader shown a status
        # instead (registered) gets it in the meta line.
        state_line = hero_meta_line(course_state, **meta)
        dated_state_line = hero_meta_line(course_state, dated=True, **meta)
        state_parts: tuple[str, ...] = ()
    else:
        dated_state_line = ""
        state_parts = course_state_parts(
            next_cohort=hero_next_cohort,
            running_cohort=running_front_cohort,
            duration_weeks=family.duration_weeks,
            hours_per_week=family.catalog_hours_per_week,
            registered=registered if campaign is not None else None,
        )
        state_line = " · ".join(state_parts)
    # The program-and-schedule section reads the cohort the reader would join,
    # else the one running now.
    schedule_cohort = hero_next_cohort or running_front_cohort
    program_modules, program_extra_homework, program_projects = _family_program_inputs(
        family,
        front_cohort=front_cohort,
        schedule_cohort=schedule_cohort,
        shared_modules=shared_modules,
        placements_by_module_id=placements_by_module_id,
        syllabus_units=syllabus_units,
        unit_due_dates=unit_due_dates,
        syllabus_rows=syllabus_rows,
        projects_by_cohort=projects_by_cohort,
        campaign_markdown=campaign.marketing_markdown if campaign is not None else "",
    )
    family_tools = tuple(tool.strip() for tool in (family.catalog_tools or ()) if str(tool).strip())
    default_seo_title = f"{family.title}: cohorts, syllabus and registration — DataTalks.Club"
    if state_driven:
        seo_title = family_seo_title(family.seo_title, default_seo_title, course_state)
        heading = family_heading(family.seo_heading, family.title)
    else:
        seo_title = family.seo_title.strip() or default_seo_title
        heading = family.seo_heading.strip() or family.title
    context = {
        "course_family": family,
        "family_seo_title": seo_title,
        "family_state_line": state_line,
        # The family's state today, for every chapter that speaks about when
        # the course runs (the program-and-schedule timeline reads
        # ``has_dates`` / ``ended_line`` from it).
        "family_course_state": course_state,
        "family_state_driven": state_driven,
        "family_dated_state_line": dated_state_line,
        "family_certificate_line": _certificate_line(
            course_state.cohort or course_state.ended_cohort
        ),
        "family_cohort_facts": (
            cohort_facts_line(
                course_state,
                duration_weeks=family.duration_weeks,
                registered=registered if campaign else None,
            )
            if state_driven
            else ""
        ),
        # One hero for this page and the registration page
        # (courses/_course_hero.html, design review D6.1).
        "family_hero": CourseHero(
            title=heading,
            heading_id="family-heading",
            lede=family_lede(family),
            summary=family.hero_summary.strip(),
            illustration_slug=family.slug,
            state_title=course_state.hero_line if state_driven else "",
            state_line=state_line,
            state_parts=state_parts,
        ),
        # The intro and the one "Program and schedule" section in the
        # campaign's section shape: the campaign's intro where it has one, the
        # family and cohort records for the program and its dates.
        "family_marketing": family_course_sections(
            campaign_marketing=(
                registration_marketing(campaign.marketing_markdown, title=campaign.title)
                if campaign is not None and campaign.marketing_markdown.strip()
                else None
            ),
            overview=overview,
            schedule_cohort=schedule_cohort,
            today=today,
            now=now_instant if timezone.localdate(now_instant := timezone.now()) == today else None,
            modules=program_modules,
            extra_homework=program_extra_homework,
            projects=program_projects,
            tools=family_tools,
            syllabus=family.syllabus,
            facts=family_course_facts(
                # How the course runs, from its editions: live cohorts and/or
                # materials a learner can take at their own pace.
                format_label=" or ".join(
                    words
                    for words, present in (
                        (
                            "live cohort",
                            any(c.delivery_mode == DeliveryMode.LIVE.value for c in cohorts),
                        ),
                        ("self-paced", materials_on_platform or self_paced_cohort is not None),
                    )
                    if present
                ).capitalize(),
                cohort=schedule_cohort,
                today=today,
                certificate=certificate_cohort is not None,
            ),
        ),
        "family_instructors": _family_instructors(family),
        "family_journey_landscape_sizes": (
            "(min-width: 36rem) and (max-width: 47.99rem) 192px, 281px"
            if family.slug == "llm-zoomcamp"
            else ""
        ),
        # The family's directory sponsors (courses.CourseSponsor), drawn with
        # the event page's sponsor block, and what each provides.
        "family_sponsors": _family_sponsors(family),
        "family_next_cohort": hero_next_cohort,
        "family_offered_cohort": offered_cohort,
        "family_offered_cohort_started": bool(
            offered_cohort is not None
            and offered_cohort.start_date is not None
            and offered_cohort.start_date <= today
        ),
        "family_register_label": f"Register for {cohort_words(offered_cohort)}",
        "cohorts": cohorts,
        "cohort_editions": editions,
        "current_edition_row": current_edition_row,
        "previous_edition_rows": previous_edition_rows,
        "family_registration": registration,
        "family_registration_href": (
            reverse("registration_campaign", args=[registration.campaign.slug])
            if registration.campaign is not None
            else ""
        ),
        # The two "next cohort" buttons of the join cards (owner decision
        # 2026-12-09): the same form, told apart by its intent.
        "family_register_self_paced_href": (
            intent_href(
                reverse("registration_campaign", args=[registration.campaign.slug]),
                INTENT_SELF_PACED,
            )
            if registration.campaign is not None
            else ""
        ),
        "family_register_notify_href": (
            intent_href(
                reverse("registration_campaign", args=[registration.campaign.slug]),
                INTENT_NOTIFY,
            )
            if registration.campaign is not None
            else ""
        ),
        "registration_cohort": registration_cohort,
        "registration_specs": family_registration_specs(
            registration_cohort,
            registered,
        ),
        "materials_url": materials_url,
        "materials_on_platform": materials_on_platform,
        "family_faq_questions": family_faq_questions,
        "family_faq_url": family_faq_url,
        # A family that runs a course also answers the catalogue's common
        # questions (courses/_common_faq_items.html) its own FAQ preview does
        # not already ask; a stub family with nothing running does not.
        "family_has_a_real_cohort": front_cohort is not None,
        # An application course answers "Can I join after a cohort starts?"
        # with its application while applications are open, and drops the
        # question once they have closed.
        "family_applications_open": applications_open,
        "family_applications_closed": applications_closed,
        "self_paced_cohort": self_paced_cohort,
        "enroll_cohort": enroll_cohort,
        "family_lede": family_lede(family),
        "family_docs_path": family_docs_path(family),
        "family_general_docs_heading": (
            "Zoomcamp logistics" if "zoomcamp" in family.slug else "Course logistics"
        ),
        "family_general_docs_links": family_general_docs_links(),
        "family_course_docs_links": family_course_docs_links(
            family,
            faq_url=family_faq_url,
            front_cohort=front_cohort,
            has_learner_projects=has_learner_projects,
            materials_url=materials_url,
        ),
        "family_starting_point": family.starting_point.strip(),
        "family_prerequisites": family.prerequisites.strip(),
        "family_transformation": transformation,
        "family_overview": overview,
        "front_cohort": front_cohort,
        "family_syllabus_rows": (
            authored_syllabus_rows(family.syllabus, syllabus_rows)
            if family.syllabus
            else syllabus_rows
        ),
        # The day the program's states ("Next deadline", past rows) were
        # decided for: the public body is cached per day.
        "today": today,
        "family_outcome_stats": outcome_stats,
        "has_learner_projects": has_learner_projects,
        "family_gallery_submissions": gallery_submissions,
        "family_submissions_fact": submissions_fact,
        "family_project_summary": family.project_summary.strip(),
        "family_tools": family_tools,
        "certificate_cohort": certificate_cohort,
        "family_first_module": first_module_row if materials_on_platform else None,
        # The landing ends on its own closing action; the site-wide Academy
        # and tour stripes under it would make three closing calls in a row.
        "hide_academy_cta": True,
        "hide_tour_cta": True,
        "family_stories": _FAMILY_STORIES_CACHE.get_or_compute(
            (family.pk, _savepoint_scope()),
            lambda: family_story_rows(
                family.testimonials.filter(
                    placement=TestimonialPlacement.COURSE,
                    published=True,
                )[:3]
            ),
        ),
        "family_project_cards": project_cards,
        "built_cohort": project_cards[0].cohort if project_cards else None,
        "og_image_url": og_image_url("course", family.slug, course_card_from_course(family)),
    }
    context.update(
        _family_page_schema(family, course_state, heading=heading, state_driven=state_driven)
    )
    # The public chapters, rendered once with no request: the FAQ's structured
    # data reads its page URL from ``faq_page_url`` instead.
    context["family_public_body"] = render_to_string(
        "courses/_family_public_body.html",
        {
            **context,
            "faq_page_url": f"{get_str_setting('site.origin.canonical')}{page_path}",
            "newsletter_page_path": page_path,
            "family_newsletter_offer": family.newsletter_offer
            if not course_state.has_dates or course_state.registration_closed
            else None,
        },
    )
    from courses.services.registration_campaigns import _all_active_campaigns

    curated_campaign_ids = (
        frozenset(campaign.suggested_campaigns.values_list("pk", flat=True))
        if campaign is not None
        else frozenset()
    )
    context[_VIEWER_INPUTS] = _FamilyViewerInputs(
        registration_cohort=registration_cohort,
        offered_cohort=offered_cohort,
        cohorts=cohorts,
        course_state=course_state if state_driven else None,
        active_campaigns=tuple(_all_active_campaigns()),
        curated_campaign_ids=curated_campaign_ids,
        approval_registration_count=(
            int(registered or 0)
            if approval and campaign is not None and campaign.current_course_id is not None
            else 0
        ),
    )
    return context


def visible_course_editions_for_family(family: Course) -> list[Cohort]:
    """Return only public editions for the family landing page."""

    prefetched = getattr(family, "_prefetched_objects_cache", None) or {}
    if "cohorts" in prefetched:
        return sorted(
            (cohort for cohort in prefetched["cohorts"] if cohort.visible),
            key=lambda cohort: (cohort.year, cohort.id),
            reverse=True,
        )
    return list(family.cohorts.filter(visible=True).order_by("-year", "-id"))
