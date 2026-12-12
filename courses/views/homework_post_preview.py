from dataclasses import replace

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpRequest
from django.shortcuts import redirect

from course_management.observability import record_event
from courses.models.cohort import Cohort
from courses.models.homework import Homework, Submission
from courses.services.deadline_availability import homework_accepting_submissions
from courses.services.launch_validation import serialize_rows
from courses.views.homework_post_context import homework_validation_context
from courses.views.homework_submission import (
    HomeworkPostData,
    process_homework_submission,
)
from courses.views.url_utils import canonical_cohort_url_kwargs


def closed_homework_submission_response(
    request: HttpRequest,
    course: Cohort,
    homework: Homework,
):
    messages.error(
        request,
        "This homework is not open for submissions.",
        extra_tags="homework",
    )
    response = redirect(
        "cohort_homework",
        **canonical_cohort_url_kwargs(course),
        homework_slug=homework.slug,
    )
    return response


def handle_homework_post(data: HomeworkPostData):
    if not homework_accepting_submissions(data.homework):
        record_event(
            "homework.submission_rejected",
            request=data.request,
            properties={
                "course_slug": data.course.slug,
                "homework_slug": data.homework.slug,
                "homework_id": data.homework.id,
                "reason": "closed",
                "state": data.homework.state,
            },
        )
        return closed_homework_submission_response(
            data.request,
            data.course,
            data.homework,
        )

    try:
        with transaction.atomic():
            rows = Homework.objects.filter(pk=data.homework.pk)
            serialize_rows(rows)
            locked = rows.get()
            if not homework_accepting_submissions(locked):
                return closed_homework_submission_response(data.request, data.course, locked)
            # The pre-write reads may have ridden the standby
            # (DB_REPLICA_UNTIL_WRITE_URL_NAMES): re-read the submission on
            # the primary inside the transaction, so a lagging standby read
            # can never double-create one.
            fresh_submission = Submission.objects.filter(
                homework=locked, student=data.request.user
            ).first()
            return process_homework_submission(replace(data, submission=fresh_submission))
    except ValidationError as error:
        record_event(
            "homework.validation_failed",
            request=data.request,
            properties={
                "course_slug": data.course.slug,
                "homework_slug": data.homework.slug,
                "homework_id": data.homework.id,
                "error_count": len(error.messages),
            },
        )
        return homework_validation_context(
            data=data,
            error=error,
        )
