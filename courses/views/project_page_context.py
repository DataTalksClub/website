import hashlib
from dataclasses import dataclass
from urllib.parse import urlparse

from django.contrib.auth.models import AnonymousUser
from django.utils import timezone
from django.utils.safestring import mark_safe

from core.ttl_cache import SharedTTLCache
from courses.models.cohort import Cohort, Enrollment, RegistrationCampaign, User
from courses.models.project import (
    PeerReview,
    PeerReviewState,
    Project,
    ProjectSubmission,
)
from courses.registration_wall import registration_wall_context
from courses.services.attempt_flow import project_guide_url
from courses.services.deadline_availability import (
    cap_deadline_cache,
    project_accepting_submissions,
)
from courses.services.enrollment_flags import learning_in_public_disabled
from courses.services.project_description import project_description_html
from courses.services.project_form_adapter import build_project_submission_form
from courses.services.project_timeline import ProjectPhase, ProjectTimeline, project_timeline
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
        **project_timeline_context(
            request,
            course,
            project,
            submission=user_details.submission,
        ),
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


def project_base_path(course: Cohort, project: Project) -> str:
    """The project page's path; the peer reviews and results pages hang off it."""

    if course.course_id:
        return f"/courses/{course.course.slug}/{course.identifier}/project/{project.slug}"
    return f"/courses/{course.slug}/project/{project.slug}"


def completed_review_count(submission: ProjectSubmission) -> int:
    """How many of the reviews assigned to this submission's author are submitted."""

    return PeerReview.objects.filter(
        reviewer=submission,
        optional=False,
        state=PeerReviewState.SUBMITTED.value,
    ).count()


def reviews_label(count: int) -> str:
    """ "1 project" / "3 projects": how many projects a learner reviews."""

    return "1 project" if count == 1 else f"{count} projects"


def project_timeline_context(
    request,
    course: Cohort,
    project: Project,
    *,
    submission: ProjectSubmission | None,
    reviews_done: int | None = None,
    timeline: ProjectTimeline | None = None,
) -> dict:
    """What the project's state notice needs to know (issue #794).

    The timeline (phase and instants, ``courses.services.project_timeline``)
    plus the reader's side of it: whether they submitted and how many of
    their required reviews are in.  The project page and the peer-reviews
    page both draw ``projects/_phase_notice.html`` from this, so they say the
    same thing.  The one extra read, the learner's finished reviews, happens
    only for a submitter once peer review has started.
    """

    timeline = timeline or project_timeline(project)
    # An anonymous copy must not outlive the phase it describes.
    cap_deadline_cache(
        request,
        timezone.now(),
        timeline.submissions_open_at,
        timeline.submission_due,
        timeline.submissions_close,
        timeline.review_due,
        timeline.reviews_close,
    )
    user = request.user
    is_authenticated = user.is_authenticated
    has_submission = submission is not None
    if reviews_done is None:
        reviews_done = (
            completed_review_count(submission)
            if submission is not None and not timeline.before_review
            else 0
        )
    required = timeline.reviews_required
    reviews_complete = has_submission and reviews_done >= required
    reviewing = timeline.phase == ProjectPhase.REVIEWING
    # Attention: reviews the learner still owes, or work they did not hand in.
    attention = (reviewing and has_submission and not reviews_complete) or (
        is_authenticated and not has_submission and not timeline.before_review
    )
    base_path = project_base_path(course, project)
    return {
        "project_timeline": timeline,
        "project_phase": timeline.phase.value,
        "project_notice_tone": "attention" if attention else "info",
        "project_reviews_label": reviews_label(required),
        "project_reviews_done": reviews_done,
        "project_reviews_complete": reviews_complete,
        "project_reviews_progress": f"{reviews_done} of {required} reviews done.",
        # Assignment and results mail skip a learner who turned submission
        # emails off, so only the others are told an email is coming.
        "project_email_promised": bool(
            is_authenticated and getattr(user, "email_submission_confirmations", None) is not False
        ),
        "project_eval_url": f"{base_path}/eval",
        "project_results_url": f"{base_path}/results",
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
