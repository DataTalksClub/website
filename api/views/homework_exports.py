"""
Homework-related data API views.

Provides views for retrieving homework submission data.
"""

from django.db.models import Exists, OuterRef, Prefetch, Q
from django.db.models.functions import Lower, Trim
from django.forms.models import model_to_dict
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.cache import add_never_cache_headers
from django.views.decorators.http import require_GET

from accounts.auth import token_required
from api.safety import error_response, require_staff_token
from courses.models.cohort import Cohort, CourseRegistration, RegistrationCampaign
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


def homework_consent_split(homework, params):
    campaign_slug = params.get("campaign")
    if not campaign_slug:
        return error_response("A registration campaign is required.", "campaign_required")
    campaign = get_object_or_404(RegistrationCampaign, slug=campaign_slug)
    if campaign.owning_course_id and campaign.owning_course_id != homework.course.course_id:
        return error_response("The campaign does not belong to this course.", "campaign_mismatch")
    counts_only = params.get("counts_only", "false")
    if counts_only not in {"true", "false"}:
        return error_response("counts_only must be true or false.", "invalid_counts_only")
    consent = (
        CourseRegistration.objects.filter(
            campaign=campaign,
            course_id=homework.course_id,
            accepted_nebius_sharing=True,
        )
        .exclude(email_normalized="")
        .filter(
            Q(user_id=OuterRef("student_id"))
            | Q(
                user__isnull=True,
                email_confirmed=True,
                email_normalized=Lower(Trim(OuterRef("student__email"))),
            )
        )
    )
    submitters = (
        homework.submission_set.annotate(consented=Exists(consent))
        .order_by("student_id")
        .values_list("student_id", "consented")
        .distinct()
    )
    groups = {True: [], False: []}
    for student_id, consented in submitters:
        groups[consented].append(student_id)

    payload = {}
    for key, ids in (("consented", groups[True]), ("not_consented", groups[False])):
        payload[key] = (
            {"count": len(ids)}
            if counts_only == "true"
            else {"count": len(ids), "student_ids": ids}
        )
    response = JsonResponse(payload)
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
    if request.GET.get("view") == "consent-split":
        return homework_consent_split(homework, request.GET)

    submissions = homework_export_submissions(homework)

    payload = homework_export_payload(course, homework, submissions)
    response = JsonResponse(payload)
    return response
