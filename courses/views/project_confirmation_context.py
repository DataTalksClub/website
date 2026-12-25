from dataclasses import dataclass

from accounts.services.timezones import format_deadline_for_user
from courses.models.cohort import Cohort
from courses.models.project import Project, ProjectSubmission
from courses.services.project_timeline import ProjectPhase, project_timeline
from courses.views.project_confirmation_fields import project_submission_fields
from courses.views.submission_formatting import (
    format_submission_lines,
)
from courses.views.submission_formatting import (
    submission_confirmation_notification_context as project_confirmation_notification_context,
)


@dataclass(frozen=True)
class ProjectConfirmationData:
    course: Cohort
    project: Project
    submission: ProjectSubmission
    update_url: str
    profile_url: str


def project_confirmation_metadata(
    data: ProjectConfirmationData,
) -> dict:
    project_due_at = data.project.submission_due_date.isoformat()
    submitted_at = data.submission.submitted_at.isoformat()
    return {
        "course_slug": data.course.slug,
        "course_title": data.course.title,
        "project_slug": data.project.slug,
        "project_title": data.project.title,
        "project_due_at": project_due_at,
        "submission_id": data.submission.id,
        "submitted_at": submitted_at,
        "update_url": data.update_url,
        "profile_url": data.profile_url,
        "update_link_text": "Update your submission",
    }


def _deadline_text(value, user) -> str:
    """An instant in the recipient's timezone, with the zone name."""

    return format_deadline_for_user(value, user)["deadline_summary"]


def project_confirmation_timeline_context(data: ProjectConfirmationData) -> dict:
    """Until when the submission can change, and the peer review that follows (issue #794).

    Read from the project's timeline, like the pages, so the email never
    states a date the system does not keep: a project the deadline sweep does
    not move gets the sequence and the link, and no automatic instant.
    """

    timeline = project_timeline(data.project)
    user = data.submission.student
    if timeline.phase == ProjectPhase.OPEN:
        update_text = (
            "You can change your submission until the deadline, "
            f"{_deadline_text(timeline.submission_due, user)}: {data.update_url}"
        )
    elif timeline.phase == ProjectPhase.LATE and timeline.submissions_close is not None:
        update_text = (
            "Changes are accepted until "
            f"{_deadline_text(timeline.submissions_close, user)}: {data.update_url}"
        )
    else:
        update_text = f"You can update your submission while the project is open: {data.update_url}"

    required = timeline.reviews_required
    projects = "1 project" if required == 1 else f"{required} projects"
    review_due = timeline.published_review_due
    if not timeline.live:
        # A self-paced edition takes no graded work: no peer review follows.
        next_steps_text = ""
    elif timeline.review_start is not None:
        by = f" by {_deadline_text(review_due, user)}" if review_due is not None else ""
        next_steps_text = (
            f"Peer review starts after {_deadline_text(timeline.review_start, user)}. "
            f"You then review {projects} on the peer-reviews page{by}."
        )
    else:
        next_steps_text = (
            f"After course staff close submissions, you review {projects} on the peer-reviews page."
        )
    return {
        "update_text": update_text,
        "next_steps_text": next_steps_text,
        "reviews_url": f"{data.update_url.rstrip('/')}/eval",
        "reviews_link_text": "Open the peer-reviews page",
    }


def project_confirmation_message_context(
    data: ProjectConfirmationData,
) -> dict:
    return {
        "email_subject": f"Project submission saved: {data.project.title}",
        "email_preview": (
            "Your project submission was saved. Review what you "
            "submitted and update it while the project is open."
        ),
        "intro_text": (
            f"Your project submission for {data.project.title} in {data.course.title} was saved."
        ),
        **project_confirmation_timeline_context(data),
    }


def project_confirmation_context(
    data: ProjectConfirmationData,
) -> dict:
    submission_fields = project_submission_fields(
        data.project,
        data.submission,
    )
    submitted_fields_text = format_submission_lines(submission_fields)
    metadata = project_confirmation_metadata(data)
    notification_context = project_confirmation_notification_context(data.profile_url)
    message_context = project_confirmation_message_context(data)

    context = {}
    context.update(metadata)
    context.update(notification_context)
    context.update(message_context)
    context["submission_fields"] = submission_fields
    context["submitted_fields_text"] = submitted_fields_text
    context["submission_summary_text"] = submitted_fields_text
    return context
