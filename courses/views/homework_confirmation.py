from dataclasses import dataclass
from typing import Any

from django.http import HttpRequest
from django.urls import reverse

from course_management.package_mail import mail_idempotency_key, send_package_mail
from courses.models.cohort import Cohort, User
from courses.models.homework import Homework, Submission
from courses.views.homework_submission_summary import (
    homework_submitted_content,
)
from courses.views.submission_formatting import (
    build_account_settings_url,
    request_base_url,
)
from courses.views.submission_formatting import (
    submission_confirmation_notification_context as homework_confirmation_notification_context,
)
from courses.views.url_utils import absolute_url_with_fallback, canonical_cohort_url_kwargs

HOMEWORK_CONFIRMATION_HANDLER = "courses.homework-submission-confirmation"
HOMEWORK_CONFIRMATION_MAX_ATTEMPTS = 10


@dataclass(frozen=True)
class HomeworkConfirmationEmailData:
    user: User
    course: Cohort
    homework: Homework
    submission: Submission
    update_url: str


@dataclass(frozen=True)
class HomeworkConfirmationData:
    course: Cohort
    homework: Homework
    submission: Submission
    update_url: str
    profile_url: str


def homework_confirmation_metadata(
    data: HomeworkConfirmationData,
) -> dict[str, Any]:
    homework_due_at = data.homework.due_date.isoformat()
    submitted_at = data.submission.submitted_at.isoformat()
    return {
        "course_slug": data.course.slug,
        "course_title": data.course.title,
        "homework_slug": data.homework.slug,
        "homework_title": data.homework.title,
        "homework_due_at": homework_due_at,
        "submission_id": data.submission.id,
        "submitted_at": submitted_at,
        "update_url": data.update_url,
        "profile_url": data.profile_url,
        "update_link_text": "Update your submission",
    }


def homework_confirmation_message_context(
    data: HomeworkConfirmationData,
) -> dict[str, str]:
    return {
        "email_subject": (f"Homework submission saved: {data.homework.title}"),
        "email_preview": (
            "Your homework submission was saved. "
            "Review what you submitted and update it while the "
            "homework is open."
        ),
        "intro_text": (
            f"Your homework submission for {data.homework.title} in {data.course.title} was saved."
        ),
        "update_text": (
            f"You can update your submission while the homework is open: {data.update_url}"
        ),
    }


def homework_confirmation_context(
    data: HomeworkConfirmationData,
) -> dict[str, Any]:
    submitted_content = homework_submitted_content(
        data.course,
        data.homework,
        data.submission,
    )
    metadata = homework_confirmation_metadata(data)
    notification_context = homework_confirmation_notification_context(data.profile_url)
    message_context = homework_confirmation_message_context(data)
    submitted_context = {
        "submission_fields": submitted_content.fields,
        "submitted_answers": submitted_content.answers,
        "submitted_fields_text": submitted_content.fields_text,
        "submitted_answers_text": submitted_content.answers_text,
        "submission_summary_text": submitted_content.summary_text,
    }

    return {
        **metadata,
        **notification_context,
        **message_context,
        **submitted_context,
    }


def build_homework_update_url(
    request: HttpRequest,
    course: Cohort,
    homework: Homework,
) -> str:
    path = reverse(
        "cohort_homework",
        kwargs={
            **canonical_cohort_url_kwargs(course),
            "homework_slug": homework.slug,
        },
    )
    return absolute_url_with_fallback(request, path, label="homework")


def send_homework_confirmation_email(data: HomeworkConfirmationEmailData) -> None:
    if not data.user.email:
        return

    send_package_mail(
        purpose="homework-submission-confirmation",
        to=data.user.email,
        context=homework_confirmation_payload_context(data),
        idempotency_key=homework_confirmation_idempotency_key(
            data.submission,
        ),
        category="submission-results",
        user=data.user,
    )


def homework_confirmation_payload_context(
    data: HomeworkConfirmationEmailData,
) -> dict[str, Any]:
    base_url = request_base_url(data.update_url)
    profile_url = build_account_settings_url(base_url)
    context_data = HomeworkConfirmationData(
        course=data.course,
        homework=data.homework,
        submission=data.submission,
        update_url=data.update_url,
        profile_url=profile_url,
    )
    return homework_confirmation_context(context_data)


def homework_confirmation_idempotency_key(submission: Submission) -> str:
    """The replay boundary for one saved submission.

    The package validates keys against ``^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$``
    and an aware ``isoformat()`` ends in ``+00:00``, whose ``+`` that pattern
    rejects, so the parts go through the shared builder rather than into an
    f-string. The key still identifies exactly one submission at one saved
    time, which is what makes a re-save a new message and a replay the same
    one.
    """

    return mail_idempotency_key(
        "homework-submission",
        str(submission.id),
        submission.submitted_at.isoformat(),
    )


def _register_handler() -> None:
    import logging
    from urllib.parse import urlunsplit

    from community_base.jobs.registry import JobContext, JobPayload, register_handler
    from community_base.jobs.runner import RetryableJobError

    logger = logging.getLogger(__name__)

    @register_handler(HOMEWORK_CONFIRMATION_HANDLER)
    def dispatch_homework_confirmation(context: JobContext, payload: JobPayload) -> None:
        del context
        submission_id = payload.get("submission_id")
        scheme = payload.get("update_scheme")
        netloc = payload.get("update_netloc")
        path = payload.get("update_path")
        if not isinstance(submission_id, int) or isinstance(submission_id, bool):
            raise ValueError("invalid_submission_id")
        if (
            not isinstance(scheme, str)
            or not scheme
            or not isinstance(netloc, str)
            or not netloc
            or not isinstance(path, str)
            or not path
        ):
            raise ValueError("invalid_update_url")
        update_url = urlunsplit((scheme, netloc, path, "", ""))

        submission = (
            Submission.objects.select_related(
                "student",
                "homework",
                "homework__course",
                "homework__course__course",
            )
            .filter(pk=submission_id)
            .first()
        )
        if submission is None or not submission.student.email:
            return

        try:
            send_homework_confirmation_email(
                HomeworkConfirmationEmailData(
                    user=submission.student,
                    course=submission.homework.course,
                    homework=submission.homework,
                    submission=submission,
                    update_url=update_url,
                )
            )
        except Exception:
            logger.error(
                "homework_confirmation_send_failed",
                extra={"submission_id": submission_id},
            )
            raise RetryableJobError("homework_confirmation_send_failed") from None


_register_handler()
