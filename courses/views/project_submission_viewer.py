from dataclasses import dataclass, field

from django.db.models import BooleanField, Value

from courses.models.project import PeerReview, ProjectSubmission, ProjectVote
from courses.votes import PROJECT_VOTES_PER_PROJECT


@dataclass
class ProjectViewerState:
    voted_submission_ids: set
    project_vote_counts: dict
    project_votes_left: int
    is_authenticated: bool = False
    review_ids: dict = field(default_factory=dict)
    own_submissions: set = field(default_factory=set)
    has_submission: bool = False
    has_assigned_reviews: bool = False


def project_viewer_state(project, course, user):
    del course
    state = ProjectViewerState(set(), {}, PROJECT_VOTES_PER_PROJECT)
    if not user.is_authenticated:
        return state

    # A vote and an own submission can have the same ID. Keep both rows,
    # distinguishing a vote (NULL) from the non-null volunteer flag. This
    # keeps the viewer's state fresh without two separate round trips.
    votes = ProjectVote.objects.filter(voter=user, submission__project=project).values_list(
        "submission_id", Value(None, output_field=BooleanField())
    )
    submissions = ProjectSubmission.objects.filter(project=project, student=user).values_list(
        "id", "volunteer_review_only"
    )
    state.is_authenticated = True
    student_submission_ids = []
    for pk, volunteer_only in votes.union(submissions, all=True):
        if volunteer_only is None:
            state.voted_submission_ids.add(pk)
        else:
            student_submission_ids.append(pk)
            if not volunteer_only:
                state.own_submissions.add(pk)

    if state.voted_submission_ids:
        count = len(state.voted_submission_ids)
        state.project_vote_counts[project.pk] = count
        state.project_votes_left = max(PROJECT_VOTES_PER_PROJECT - count, 0)
    state.has_submission = bool(state.own_submissions)
    state.review_ids, state.has_assigned_reviews = _project_viewer_reviews(
        project, student_submission_ids
    )
    return state


def _project_viewer_reviews(project, student_submission_ids):
    if not student_submission_ids:
        return {}, False
    review_ids = {}
    has_assigned_reviews = False
    reviews = PeerReview.objects.filter(
        reviewer_id__in=student_submission_ids,
        submission_under_evaluation__project=project,
    ).only("submission_under_evaluation_id", "optional", "state")
    for review in reviews:
        eval_id = review.submission_under_evaluation_id
        review_ids[eval_id] = review
        if not review.optional:
            has_assigned_reviews = True

    return review_ids, has_assigned_reviews
