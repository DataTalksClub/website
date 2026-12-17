import hashlib
from dataclasses import dataclass
from urllib.parse import urlparse

from community_base.coursework.deadlines import effective_deadline
from django.contrib.auth.models import AnonymousUser
from django.utils import timezone
from django.utils.safestring import mark_safe

from accounts.services.timezones import SCHEDULE_DATETIME_FORMAT, format_user_datetime
from core.ttl_cache import SharedTTLCache
from courses.models.cohort import Cohort, Enrollment, RegistrationCampaign, User
from courses.models.project import (
    Project,
    ProjectState,
    ProjectSubmission,
)
from courses.registration_wall import registration_wall_context
from courses.services.attempt_flow import project_guide_url
from courses.services.deadline_availability import project_accepting_submissions
from courses.services.enrollment_flags import learning_in_public_disabled
from courses.services.project_description import project_description_html
from courses.services.project_form_adapter import build_project_submission_form
from courses.services.registration_campaigns import active_campaign_for_cohort
from courses.views.homework_context import _savepoint_scope

#: A project's rendered brief, shared across workers and viewers.  The brief
#: is viewer-independent Markdown rendered on every project detail hit; a long
#: brief costs milliseconds of CPU per render while its source changes only
#: with a project write (which replaces the generation at once).  The key
#: carries a digest of the rendered sources so an in-memory edit that has not
#: been saved yet never reads another revision's HTML back (tests do this).
_PROJECT_DESCRIPTION_CACHE: SharedTTLCache[tuple[str, tuple[str, ...]], str] = SharedTTLCache(
    "courses.project_description_html",
    ttl_seconds=3600.0,
    invalidated_by_labels=frozenset({"courses.project"}),
)


def cached_project_description_html(project: Project):
    """The project's brief as sanitized HTML, rendered at most once per revision."""

    if project.pk is None:
        return project_description_html(project)
    digest = hashlib.sha256(
        f"{project.description or ''}\x1f{project.instructions_url or ''}".encode()
    ).hexdigest()[:16]
    rendered = _PROJECT_DESCRIPTION_CACHE.get_or_compute(
        (f"{project.pk}:{digest}", _savepoint_scope()),
        lambda: str(project_description_html(project)),
    )
    return mark_safe(rendered)


@dataclass(frozen=True)
class ProjectContextUserDetails:
    submission: ProjectSubmission | None
    enrollment: Enrollment | None
    certificate_name: str | None


def project_build_context(
    request,
    course: Cohort,
    project: Project,
    *,
    practice: bool = False,
    description_html: str | None = None,
    registration_campaign: RegistrationCampaign | None = None,
    registration_campaign_loaded: bool = False,
) -> dict:
    """``practice``: a self-paced reader (``self_paced.practice_notice``) is never enrolled."""

    user = request.user
    is_authenticated = user.is_authenticated
    accepting_submissions = project_accepting_submissions(project) and not practice
    wall_context = registration_wall_context(course, user)
    wall_blocked = bool(wall_context["registration_wall_blocked"])
    load_viewer_rows = is_authenticated and not wall_blocked and not practice
    if load_viewer_rows:
        user_details = project_context_user_details(user, course, project)
    else:
        user_details = ProjectContextUserDetails(None, None, None)
    disable_learning_in_public = learning_in_public_disabled(user_details.enrollment)

    guide_url = project_guide_url(project)
    if guide_url:
        description_html = ""
    elif description_html is None:
        description_html = cached_project_description_html(project)

    wall_status = wall_context.get("registration_wall_status")
    if wall_blocked and wall_status not in {"pending", "rejected"}:
        resolved_campaign = (
            registration_campaign
            if registration_campaign_loaded
            else active_campaign_for_cohort(course)
        )
    else:
        resolved_campaign = None

    return {
        "course": course,
        **wall_context,
        "registration_campaign": resolved_campaign,
        "course_family": course.course,
        "project": project,
        "submission": user_details.submission,
        "has_submission": user_details.submission is not None,
        "is_authenticated": is_authenticated,
        "disabled": not accepting_submissions or wall_blocked,
        "accepting_submissions": accepting_submissions,
        **project_timing_context(project, request),
        "project_description_html": description_html,
        "project_guide_url": guide_url,
        **project_instructions_context(
            course,
            project,
            has_onsite_instructions=bool(description_html),
        ),
        "certificate_name": user_details.certificate_name,
        "disable_learning_in_public": disable_learning_in_public,
        "project_form": build_project_submission_form(
            project,
            user=user if load_viewer_rows else AnonymousUser(),
            enrollment=user_details.enrollment,
            viewer_rows_loaded=True,
            submission=user_details.submission,
        ),
    }


def project_timing_context(project: Project, request) -> dict[str, bool | str]:
    """Which side of the submission deadline the project page is on.

    A project still in ``CLOSED`` before its deadline has not opened yet; one
    past its deadline (or already in review/completed) has closed.  The page
    says which, rather than offering a login to submit into a closed form.
    """

    closing_time = effective_deadline(project.submission_due_date)
    now = timezone.now()
    deadline_passed = project.submission_due_date <= now
    not_open_yet = project.state == ProjectState.CLOSED.value and not deadline_passed
    closed_title = (
        "Submissions closed on "
        + format_user_datetime(closing_time, request, fmt=SCHEDULE_DATETIME_FORMAT)
        if closing_time <= now
        else "Submissions are closed"
    )
    return {
        "deadline_passed": deadline_passed,
        "submissions_not_open_yet": not_open_yet,
        "submissions_closed_title": closed_title,
    }


def _is_github_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "github.com" or host.endswith(".github.com")


def project_instructions_context(
    course: Cohort,
    project: Project,
    *,
    has_onsite_instructions: bool = False,
) -> dict[str, str]:
    """The project's external instructions link (legacy courses only).

    New-format courses (``curriculum_format`` in ``shared`` / ``modules``)
    render the actual project instructions directly on-site instead of sending
    learners out to GitHub.  Only legacy cohorts keep the GitHub instructions
    link and cohort-folder fallback.
    """

    if course.curriculum_format != Cohort.CurriculumFormat.LEGACY:
        if has_onsite_instructions:
            return {"project_instructions_url": "", "project_instructions_label": ""}
        if project.instructions_url and not _is_github_url(project.instructions_url):
            return {
                "project_instructions_url": project.instructions_url,
                "project_instructions_label": "Instructions",
            }
        return {"project_instructions_url": "", "project_instructions_label": ""}

    if project.instructions_url:
        return {
            "project_instructions_url": project.instructions_url,
            "project_instructions_label": "Instructions",
        }
    family = course.course
    repository_url = (family.github_repo_url if family else "") or course.github_repo_url
    if not repository_url or not course.identifier:
        return {"project_instructions_url": "", "project_instructions_label": ""}
    return {
        "project_instructions_url": (
            f"{repository_url.rstrip('/')}/tree/HEAD/cohorts/{course.identifier}"
        ),
        "project_instructions_label": "Course materials on GitHub",
    }


def project_context_user_details(
    user: User,
    course: Cohort,
    project: Project,
) -> ProjectContextUserDetails:
    from courses.services.learner_state import (
        learner_enrollments,
        learner_project_submissions,
        learner_value_active,
    )

    if learner_value_active():
        snap = learner_project_submissions(user).get(project.pk)
        if snap is not None and not snap.volunteer_review_only:
            project_submission = (
                ProjectSubmission.objects.filter(
                    pk=snap.pk,
                    student=user,
                    volunteer_review_only=False,
                )
                .select_related("enrollment")
                .first()
            )
        else:
            project_submission = None
        if project_submission is not None and project_submission.enrollment_id is not None:
            enrollment = project_submission.enrollment
        else:
            enr_snap = next(
                (row for row in learner_enrollments(user) if row.course_id == course.pk),
                None,
            )
            enrollment = (
                Enrollment.objects.filter(pk=enr_snap.pk, student=user).first()
                if enr_snap is not None
                else None
            )
    else:
        project_submission = (
            ProjectSubmission.objects.filter(
                project=project,
                student=user,
                volunteer_review_only=False,
            )
            .select_related("enrollment")
            .first()
        )
        # A page view never enrolls (and so never writes to the primary): the
        # submit POST creates the enrollment inside its save transaction
        # (``ProjectSubmissionForm._save_enrollment``), like a homework submit.
        if project_submission is not None and project_submission.enrollment_id is not None:
            enrollment = project_submission.enrollment
        else:
            enrollment = Enrollment.objects.filter(student=user, course=course).first()
    if enrollment is not None:
        # Attach the already-loaded request.user so form initial construction
        # (``learner_profile_certificate_name(enrollment)``) reuses ``user`` and
        # its cached ``learner_profile`` instead of re-querying both tables.
        enrollment.student = user
    certificate_name = project_context_certificate_name(user, enrollment)
    return ProjectContextUserDetails(
        submission=project_submission,
        enrollment=enrollment,
        certificate_name=certificate_name,
    )


def project_context_submission(
    user: User,
    project: Project,
) -> ProjectSubmission | None:
    return ProjectSubmission.objects.filter(
        project=project,
        student=user,
        volunteer_review_only=False,
    ).first()


def project_context_certificate_name(
    user: User,
    enrollment: Enrollment | None,
) -> str | None:
    from courses.models.learner_profile import learner_profile_for, profile_field_default

    profile = learner_profile_for(user)
    certificate_name = (
        profile.certificate_name
        if profile is not None
        else profile_field_default("certificate_name")
    )
    if certificate_name:
        return certificate_name
    return enrollment.display_name if enrollment else ""
