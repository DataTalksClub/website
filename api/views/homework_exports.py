"""
Homework-related data API views.

Provides views for retrieving homework submission data.
"""

from django.db.models import Prefetch
from django.forms.models import model_to_dict
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.cache import add_never_cache_headers
from django.views.decorators.http import require_GET

from accounts.auth import token_required
from api.safety import require_staff_token
from courses.models.cohort import Cohort
from courses.models.homework import (
    Answer,
    Homework,
)


def homework_export_submission_answers(submission):
    answer_values = submission.answer_set.values("question_id", "answer_text", "is_correct")
    return list(answer_values)


def homework_export_submission_data(submission):
    answers = homework_export_submission_answers(submission)
    return {
        "student_id": submission.student_id,
        "homework_link": submission.homework_link,
        "learning_in_public_links": submission.learning_in_public_links,
        "time_spent_lectures": submission.time_spent_lectures,
        "time_spent_homework": submission.time_spent_homework,
        "problems_comments": submission.problems_comments,
        "faq_contribution_url": submission.faq_contribution_url,
        "questions_score": submission.questions_score,
        "faq_score": submission.faq_score,
        "learning_in_public_score": submission.learning_in_public_score,
        "total_score": submission.total_score,
        "answers": answers,
    }


def homework_export_submissions(homework):
    answers_queryset = Answer.objects.all()
    answers_prefetch = Prefetch("answer_set", queryset=answers_queryset)
    submissions = homework.submission_set.prefetch_related(answers_prefetch)
    all_submissions = submissions.all()
    return all_submissions


def homework_export_payload(course, homework, submissions):
    submission_records = []
    for submission in submissions:
        submission_record = homework_export_submission_data(submission)
        submission_records.append(submission_record)

    course_data = model_to_dict(course, exclude=["students", "first_homework_scored"])
    homework_data = model_to_dict(homework)
    return {
        "course": course_data,
        "homework": homework_data,
        "submissions": submission_records,
    }


def homework_submission_summary(homework):
    submissions = homework.submission_set.order_by("submitted_at", "pk").values(
        "student_id",
        "submitted_at",
        "questions_score",
        "faq_score",
        "learning_in_public_score",
        "total_score",
    )
    response = JsonResponse({"homework_state": homework.state, "submissions": list(submissions)})
    add_never_cache_headers(response)
    return response


@require_GET
@token_required
def homework_data_view(request, course_slug: str, homework_slug: str):
    """Export the homework and its submissions, optionally as a summary."""
    # Every learner's answers and scores for the homework, plus the correct
    # answer flag on each one.  An operator export, like its project sibling.
    staff_error = require_staff_token(request)
    if staff_error:
        return staff_error

    course = get_object_or_404(Cohort, slug=course_slug)

    homework = get_object_or_404(Homework, course=course, slug=homework_slug)
    if request.GET.get("view") == "summary":
        return homework_submission_summary(homework)

    submissions = homework_export_submissions(homework)

    payload = homework_export_payload(course, homework, submissions)
    response = JsonResponse(payload)
    return response
