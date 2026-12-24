import logging
from copy import copy
from dataclasses import dataclass
from functools import partial
from urllib.parse import urlsplit

from django.contrib import messages
from django.db import transaction
from django.http import HttpRequest
from django.shortcuts import redirect
from django.utils import timezone

from course_management.observability import record_event
from courses.homework_answer_checks import validate_posted_numeric_answers
from courses.models.cohort import Cohort, Enrollment
from courses.models.homework import (
    Answer,
    Homework,
    Question,
    Submission,
)
from courses.registration_wall import require_registration_approval
from courses.services.enrollment import enroll_learner
from courses.services.registration_flow import insert_job_intent_once
from courses.views.homework_confirmation import (
    HOMEWORK_CONFIRMATION_HANDLER,
    HOMEWORK_CONFIRMATION_MAX_ATTEMPTS,
    HomeworkConfirmationEmailData,
    build_homework_update_url,
    homework_confirmation_idempotency_key,
    send_homework_confirmation_email,
)
from courses.views.homework_submission_fields import (
    HomeworkSubmissionFieldData,
    apply_homework_submission_fields,
)
from courses.views.url_utils import canonical_cohort_url_kwargs


@dataclass(frozen=True)
class HomeworkPostData:
    request: HttpRequest
    course: Cohort
    homework: Homework
    questions: list[Question]
    submission: Submission | None
    enrollment: Enrollment | None


def homework_answers_from_post(request):
    answers_dict = {}
    posted_answers = request.POST.lists()
    for answer_id, answer in posted_answers:
        if not answer_id.startswith("answer_"):
            continue
        cleaned_answer_items = []
        for answer_item in answer:
            cleaned_answer_item = answer_item.strip()
            cleaned_answer_items.append(cleaned_answer_item)
        answers_dict[answer_id] = ",".join(cleaned_answer_items)
    return answers_dict


def homework_submission_for_user(user, course, homework, submission, enrollment=None):
    if submission is not None:
        updated = copy(submission)
        updated.submitted_at = timezone.now()
        return updated

    if enrollment is None:
        enrollment, _ = enroll_learner(user, course)
    return Submission(homework=homework, student=user, enrollment=enrollment)


def save_homework_answers(submission, questions, answers_dict, *, invalidate_learner=True):
    answers = [
        Answer(
            submission=submission,
            question=question,
            answer_text=answers_dict.get(f"answer_{question.id}"),
        )
        for question in questions
    ]
    if not answers:
        return

    Answer.objects.bulk_create(
        answers,
        update_conflicts=True,
        unique_fields=["submission", "question"],
        update_fields=["answer_text"],
    )
    if invalidate_learner:
        from courses.services.learner_state import bump_learner_state

        bump_learner_state(user_ids=[submission.student_id])


logger = logging.getLogger(__name__)


def register_homework_submission_callbacks(data, submission):
    user = data.request.user
    if not getattr(user, "email", ""):
        return
    update_url = build_homework_update_url(
        data.request,
        data.course,
        data.homework,
    )
    confirmation_data = HomeworkConfirmationEmailData(
        user=user,
        course=data.course,
        homework=data.homework,
        submission=submission,
        update_url=update_url,
    )
    try:
        split_url = urlsplit(update_url)
        insert_job_intent_once(
            HOMEWORK_CONFIRMATION_HANDLER,
            homework_confirmation_idempotency_key(submission),
            {
                "submission_id": submission.pk,
                "update_scheme": split_url.scheme,
                "update_netloc": split_url.netloc,
                "update_path": split_url.path,
            },
            max_attempts=HOMEWORK_CONFIRMATION_MAX_ATTEMPTS,
        )
    except Exception:
        logger.exception(
            "homework_confirmation_dispatch_failed",
            extra={"submission_id": submission.pk},
        )
        email_callback = partial(
            send_homework_confirmation_email,
            confirmation_data,
        )
        transaction.on_commit(email_callback)


def homework_submission_success_response(request, course, homework):
    success_message = "Saved. You can update it at any point before the deadline."
    messages.success(
        request,
        success_message,
        extra_tags="homework",
    )
    response = redirect(
        "cohort_homework",
        **canonical_cohort_url_kwargs(course),
        homework_slug=homework.slug,
    )
    return response


def save_homework_submission_data(data):
    user = data.request.user
    answers_dict = homework_answers_from_post(data.request)
    validate_posted_numeric_answers(data.questions, answers_dict)
    submission = homework_submission_for_user(
        user,
        data.course,
        data.homework,
        data.submission,
        data.enrollment,
    )
    field_data = HomeworkSubmissionFieldData(
        submission=submission,
        request=data.request,
        course=data.course,
        homework=data.homework,
        user=user,
    )
    apply_homework_submission_fields(field_data)
    # The homework, student and enrollment rows were loaded or written in
    # this request, so full_clean's per-key existence queries (three primary
    # round trips) prove nothing; every field value is still validated.
    submission.full_clean(
        exclude=["homework", "student", "enrollment"],
        validate_unique=False,
    )
    # The enclosing transaction commits the submission and its answer upserts
    # together, so the submission's post-commit stamp also covers the answers.
    submission.save()
    save_homework_answers(submission, data.questions, answers_dict, invalidate_learner=False)
    return submission


def process_homework_submission(data: HomeworkPostData):
    require_registration_approval(data.course, data.request.user)
    is_update = data.submission is not None
    submission = save_homework_submission_data(data)
    record_event(
        "homework.submitted",
        request=data.request,
        properties={
            "course_slug": data.course.slug,
            "homework_slug": data.homework.slug,
            "homework_id": data.homework.id,
            "submission_id": submission.id,
            "enrollment_id": submission.enrollment_id,
            "is_update": is_update,
            "question_count": len(data.questions),
        },
    )
    register_homework_submission_callbacks(data, submission)
    return homework_submission_success_response(
        data.request,
        data.course,
        data.homework,
    )
