from dataclasses import replace

from community_base.coursework.deadlines import deadline_is_due
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.http import HttpRequest
from django.shortcuts import redirect
from django.utils import timezone

from course_management.observability import record_event
from courses.models.cohort import Cohort
from courses.models.homework import Homework, HomeworkState, Submission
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


def _accepting_under_lock(homework: Homework) -> bool:
    rows = Homework.objects.filter(pk=homework.pk)
    matched = rows.filter(state=HomeworkState.OPEN.value, due_date=homework.due_date).update(
        id=F("id")
    )
    # The UPDATE compared state and deadline while serializing with other
    # submissions and administrative writes. Once the deadline is due the
    # current cohort mode matters, so check the clock after locking.
    if matched and not deadline_is_due(homework.due_date, timezone.now()):
        return True
    if not matched:
        serialize_rows(rows)
    return homework_accepting_submissions(rows.get())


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
            if not _accepting_under_lock(data.homework):
                return closed_homework_submission_response(data.request, data.course, data.homework)
            # The pre-write reads may have ridden the standby
            # (DB_REPLICA_UNTIL_WRITE_URL_NAMES): re-read the submission on
            # the primary inside the transaction, so a lagging standby read
            # can never double-create one.
            fresh_submission = Submission.objects.filter(
                homework=data.homework, student=data.request.user
            ).first()
            data = replace(data, submission=fresh_submission)
            return process_homework_submission(data)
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
