import logging
from collections.abc import Iterable
from dataclasses import dataclass

from community_base.coursework.attempt_flow import REVIEW_PAGE, review_heading
from community_base.coursework.github_commit import github_commit_url
from community_base.coursework.peer_review_form import evaluation_form
from django.http import HttpRequest

from courses.models.cohort import Cohort, Enrollment
from courses.models.project import (
    PeerReview,
    Project,
    ReviewCriteria,
    project_yaml_criteria,
)
from courses.services.attempt_flow import project_rail_context
from courses.services.deadline_availability import project_accepting_reviews
from courses.votes import (
    PROJECT_VOTES_PER_PROJECT,
    get_project_vote_state,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProjectEvalSubmitPage:
    course: Cohort
    project: Project
    review: PeerReview
    review_criteria: Iterable[ReviewCriteria]


def project_eval_submit_context(request: HttpRequest, page: ProjectEvalSubmitPage):
    # Read-only by contract (audit BE-07): building the review page must not
    # create an enrollment.  The resolved review already carries the
    # authoritative participation relations; a missing enrollment renders
    # with learning-in-public enabled.
    enrollment = Enrollment.objects.filter(
        student=request.user,
        course=page.course,
    ).first()
    context = project_eval_build_context(
        page.project,
        page.review,
        page.review_criteria,
        enrollment,
    )
    context.update(
        project_rail_context(page.project, page=REVIEW_PAGE, current_review_id=page.review.pk)
    )
    context["course"] = page.course
    context["course_family"] = page.course.course
    add_project_eval_vote_context(request, page, context)
    return context


def project_eval_build_context(
    project: Project,
    review: PeerReview,
    review_criteria: Iterable[ReviewCriteria],
    enrollment: Enrollment | None = None,
):
    submission = review.submission_under_evaluation
    review_context = project_eval_review_context(
        project,
        review,
        review_criteria,
        enrollment,
    )

    context = {
        "project": project,
        "review": review,
        "submission": submission,
        **review_context,
    }

    return context


def project_eval_review_context(
    project,
    review,
    review_criteria,
    enrollment,
):
    accepting_submissions = project_eval_accepting_submissions(project)
    disabled = not accepting_submissions
    yaml_criteria = project_yaml_criteria(project)
    if yaml_criteria:
        criteria_response_pairs = []
        yaml_form = evaluation_form(
            yaml_criteria,
            review.criteria_scores or {},
            readonly=disabled,
        )
    else:
        responses_by_criteria_id = project_eval_responses_by_criteria_id(review)
        criteria_response_pairs = project_eval_criteria_response_pairs(
            review_criteria,
            responses_by_criteria_id,
        )
        yaml_form = None
    disable_learning_in_public = project_eval_disable_learning_in_public(enrollment)
    submission = review.submission_under_evaluation

    context = {
        "criteria_response_pairs": criteria_response_pairs,
        "evaluation_form": yaml_form,
        **_heading_context(review, project),
        "commit_url": github_commit_url(submission.github_link, submission.commit_id),
        "accepting_submissions": accepting_submissions,
        "disabled": disabled,
        "disable_learning_in_public": disable_learning_in_public,
    }

    return context


def add_project_eval_vote_context(request, page, context):
    voted_submission_ids, project_vote_counts = get_project_vote_state(
        request.user,
        page.course,
    )
    context["voted_submission_ids"] = voted_submission_ids
    submission = context["submission"]
    project_votes_count = project_vote_counts.get(submission.project_id, 0)
    vote_limit_reached = (
        submission.id not in voted_submission_ids
        and project_votes_count >= PROJECT_VOTES_PER_PROJECT
    )
    context["vote_limit_reached"] = vote_limit_reached
    context["project_votes_per_project"] = PROJECT_VOTES_PER_PROJECT


def project_eval_criteria_response_pairs(
    review_criteria,
    responses_by_criteria_id,
):
    criteria_response_pairs = []
    for criteria in review_criteria:
        response = responses_by_criteria_id.get(criteria.id)
        selected_indexes = criteria_response_answer_indexes(response)
        annotate_criteria_options(criteria, selected_indexes)
        criteria_response_pair = (criteria, response)
        criteria_response_pairs.append(criteria_response_pair)
    return criteria_response_pairs


def project_eval_responses_by_criteria_id(review):
    responses_by_criteria_id = {}
    # Joined: without this every response pays one round trip for its
    # criterion (one standby read per rubric row, per render).
    criteria_responses = review.criteria_responses.select_related("criteria").all()
    for response in criteria_responses:
        responses_by_criteria_id[response.criteria.id] = response
    return responses_by_criteria_id


def criteria_response_answer_indexes(response):
    if response is None:
        return set()

    raw_answer = response.answer or ""
    stripped_answer = raw_answer.strip()
    answers = stripped_answer.split(",")
    answer_indexes = set()
    for answer in answers:
        if not answer:
            continue
        try:
            answer_index = int(answer)
        except ValueError:
            # Rendering only pre-selects options; an unreadable stored value
            # selects nothing here. Scoring refuses it via the model parser.
            logger.warning(
                "Ignoring unparsable answer %r on criteria response %s",
                answer,
                response.pk,
            )
            continue
        answer_indexes.add(answer_index)
    return answer_indexes


def annotate_criteria_options(criteria, selected_indexes):
    for index, option in enumerate(criteria.options, start=1):
        option["index"] = index
        option["is_selected"] = index in selected_indexes


def project_eval_accepting_submissions(project):
    return project_accepting_reviews(project)


def project_eval_disable_learning_in_public(enrollment):
    if enrollment is None:
        return False
    return enrollment.disable_learning_in_public


def _heading_context(review, project) -> dict:
    heading = review_heading(review, project.course_id)
    return {
        "peer_pseudonym": heading["peer_name"],
        "review_heading": heading["heading"],
        "submission_description": heading["description"],
    }
