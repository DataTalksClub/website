from collections import defaultdict

from community_base.coursework.github_commit import github_commit_url
from community_base.coursework.peer_pseudonym import peer_pseudonym
from community_base.coursework.project_criteria import (
    is_review_complete,
    settle_completion,
)
from community_base.coursework.project_results import project_result
from django.db.models import QuerySet
from django.shortcuts import get_object_or_404, render
from django.urls import reverse

from courses.models.cohort import Cohort
from courses.models.project import (
    CriteriaResponse,
    PeerReview,
    PeerReviewState,
    Project,
    ProjectEvaluationScore,
    ProjectState,
    ProjectSubmission,
    criteria_for_project,
    project_yaml_criteria,
)
from courses.templatetags.custom_filters import user_deadline
from courses.views.url_utils import canonical_cohort_url_kwargs, get_cohort_or_404


def answer_option_indexes(answer: str) -> list[int]:
    if not answer:
        return []

    indexes = []
    values = answer.split(",")
    for value in values:
        value = value.strip()
        if value:
            option_number = int(value)
            option_index = option_number - 1
            indexes.append(option_index)
    return indexes


def _criteria_responses_for_scores(
    submission: ProjectSubmission,
    scores: list[ProjectEvaluationScore],
) -> QuerySet[CriteriaResponse]:
    criteria_ids = []
    for score in scores:
        criteria_id = score.review_criteria_id
        criteria_ids.append(criteria_id)
    return CriteriaResponse.objects.filter(
        review__submission_under_evaluation=submission,
        review__state=PeerReviewState.SUBMITTED.value,
        criteria_id__in=criteria_ids,
    )


def _option_votes_by_criteria(responses):
    votes_by_criteria = {}
    for response in responses:
        votes = votes_by_criteria.get(response.criteria_id)
        if votes is None:
            votes = defaultdict(int)
            votes_by_criteria[response.criteria_id] = votes
        option_indexes = answer_option_indexes(response.answer)
        for option_index in option_indexes:
            votes[option_index] += 1
    return votes_by_criteria


def _score_option_vote_counts(score, option_votes):
    vote_counts = []
    for index, option in enumerate(score.review_criteria.options):
        option_vote_count = option.copy()
        option_vote_count["votes"] = option_votes.get(index, 0)
        vote_counts.append(option_vote_count)
    return vote_counts


def annotate_scores_with_option_votes(
    submission: ProjectSubmission,
    scores: list[ProjectEvaluationScore],
) -> None:
    responses = _criteria_responses_for_scores(submission, scores)
    votes_by_criteria = _option_votes_by_criteria(responses)
    for score in scores:
        # A criterion can legitimately have no responses: the no-review
        # fallback saves median evaluation scores without any submitted
        # review.  Missing votes render as zero per option; they do not
        # change the awarded score.
        score.option_vote_counts = _score_option_vote_counts(
            score,
            votes_by_criteria.get(score.review_criteria_id, {}),
        )


def project_results(request, course_slug, project_slug, cohort_identifier=None):
    course = get_cohort_or_404(course_slug, cohort_identifier)
    project = get_object_or_404(
        Project, course=course, slug=project_slug
    )
    context = _project_results_context(course, project, request.user, request)

    response = render(request, "projects/results.html", context)
    return response


def project_results_are_final(project) -> bool:
    """A project's results exist only once it is completed.

    Scoring (``score_project``) writes every score and the pass mark and moves
    the project to ``CO`` in one step.  In every earlier state (closed,
    collecting submissions, peer reviewing) the submission's score fields are
    still their defaults, so "0" and "not passed" there mean "not scored yet",
    never "failed".
    """
    return project.state == ProjectState.COMPLETED.value


def _results_pending(project, submission, viewer) -> dict:
    """What the learner is told while the results are not final yet."""
    url_kwargs = {
        **canonical_cohort_url_kwargs(project.course),
        "project_slug": project.slug,
    }
    project_url = reverse("cohort_project", kwargs=url_kwargs)
    pending = {
        "title": "Results are not ready yet",
        "project_url": project_url,
        "project_title": project.title,
        "button_url": project_url,
        "button_label": "Back to the project",
        "show_project_link": False,
    }
    if project.state == ProjectState.PEER_REVIEWING.value:
        assigned = PeerReview.objects.filter(reviewer=submission, optional=False)
        total = assigned.count()
        done = assigned.filter(state=PeerReviewState.SUBMITTED.value).count()
        due = user_deadline(project.peer_review_due_date, viewer)
        message = (
            f"Peer review is in progress until {due}. Your score and the "
            "pass or fail outcome are published after peer review closes and "
            "the project is scored."
        )
        if total:
            message += (
                f" You have submitted {done} of {total} assigned "
                f"peer review{'' if total == 1 else 's'}."
            )
        pending.update(
            message=message,
            button_url=reverse("cohort_projects_eval", kwargs=url_kwargs),
            button_label="Go to peer reviews",
            show_project_link=True,
        )
    elif project.state == ProjectState.COLLECTING_SUBMISSIONS.value:
        due = user_deadline(project.submission_due_date, viewer)
        pending["message"] = (
            f"The project is still open for submissions until {due}. Peer "
            "review comes next; your score and the pass or fail outcome are "
            "published after peer review closes and the project is scored."
        )
    else:
        pending["message"] = (
            "This project has not been scored. Your score and the pass or "
            "fail outcome are published after peer review closes and the "
            "project is scored."
        )
    return pending


def _project_results_context(course, project, user, viewer=None):
    if not user.is_authenticated:
        return {
            "course": course,
            "course_family": course.course,
            "project": project,
            "is_authenticated": False,
        }

    submissions = ProjectSubmission.objects.filter(
        project=project,
        student=user,
        volunteer_review_only=False,
    )
    submission = submissions.first()
    if submission is None:
        # Legitimate state: an enrolled reader who did not submit (or only
        # volunteered to review).  The template owns the empty state; querying
        # results with a null submission here would crash on
        # submission.project instead of reaching it.
        return {
            "course": course,
            "course_family": course.course,
            "project": project,
            "submission": None,
            "scores": [],
            "feedback": [],
            "is_authenticated": True,
        }
    if not project_results_are_final(project):
        # No outcome, scores or peer feedback before completion: reviewers can
        # still change their reviews, and nothing has been scored.
        return {
            "course": course,
            "course_family": course.course,
            "project": project,
            "submission": submission,
            "results_ready": False,
            "results_pending": _results_pending(project, submission, viewer or user),
            "scores": [],
            "yaml_result": None,
            "commit_url": github_commit_url(
                submission.github_link,
                submission.commit_id,
            ),
            "feedback": [],
            "is_authenticated": True,
        }
    yaml_criteria = project_yaml_criteria(project)
    yaml_result = None
    if yaml_criteria:
        submitted_reviews = list(
            PeerReview.objects.filter(
                submission_under_evaluation=submission,
                state=PeerReviewState.SUBMITTED.value,
            )
        )
        settled = settle_completion(submitted_reviews, yaml_criteria)
        complete_reviews = [r for r in settled if is_review_complete(r)]
        yaml_result = project_result(
            yaml_criteria,
            complete_reviews,
            passing_score=project.points_to_pass,
            reviewed_enough=submission.reviewed_enough_peers,
        )
        scores = []
    else:
        scores = _project_results_scores(submission)
    feedback = _project_results_feedback(submission)
    for review in feedback:
        review.peer_pseudonym = peer_pseudonym(
            review.reviewer.student_id,
            course.pk,
        )
    return {
        "course": course,
        "course_family": course.course,
        "project": project,
        "submission": submission,
        "results_ready": True,
        "scores": scores,
        "yaml_result": yaml_result,
        "commit_url": github_commit_url(
            submission.github_link,
            submission.commit_id,
        ),
        "feedback": feedback,
        "is_authenticated": True,
    }

def _project_results_scores(submission):
    scores = ProjectEvaluationScore.objects.filter(submission=submission)
    scores = scores.prefetch_related("review_criteria")
    scores_list = list(scores)
    criteria_order = {
        criteria.id: position
        for position, criteria in enumerate(
            criteria_for_project(submission.project)
        )
    }
    scores_list.sort(
        key=lambda score: (
            criteria_order.get(score.review_criteria_id, len(criteria_order)),
            score.review_criteria_id,
        )
    )
    annotate_scores_with_option_votes(submission, scores_list)
    return scores_list


def _project_results_feedback(submission):
    feedback = PeerReview.objects.filter(
        submission_under_evaluation=submission,
        state=PeerReviewState.SUBMITTED.value,
        note_to_peer__isnull=False,
        note_to_peer__gt="",
    ).select_related("reviewer")
    return list(feedback)
