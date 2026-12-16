from dataclasses import dataclass, field

from django.db.models import BooleanField, Count, Value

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
    submission_count: int | None = None


def project_viewer_state(project, course, user):
    del course
    state = ProjectViewerState(set(), {}, PROJECT_VOTES_PER_PROJECT)
    if not user.is_authenticated:
        return state

    # Keep private rows scoped to this viewer on both sides of each
    # relationship. An aggregate branch supplies the paginator's public
    # count even when the viewer has neither votes nor a submission.
    empty_flag = Value(None, output_field=BooleanField())
    reviews = PeerReview.objects.filter(
        reviewer__project=project,
        reviewer__student=user,
        submission_under_evaluation__project=project,
    ).values_list(Value("review"), "pk", "optional", "submission_under_evaluation_id", "state")
    votes = ProjectVote.objects.filter(voter=user, submission__project=project).values_list(
        Value("vote"), "submission_id", empty_flag, Value(0), Value("")
    )
    submissions = ProjectSubmission.objects.filter(project=project, student=user).values_list(
        Value("own"), "id", "volunteer_review_only", Value(0), Value("")
    )
    totals = (
        ProjectSubmission.objects.filter(project=project, volunteer_review_only=False)
        .values("project_id")
        .annotate(total=Count("pk"))
        .values_list(Value("total"), "total", empty_flag, Value(0), Value(""))
    )
    state.is_authenticated = True
    state.submission_count = 0
    for kind, pk, flag, target, status in reviews.union(votes, submissions, totals, all=True):
        if kind == "review":
            state.review_ids[target] = PeerReview(
                pk=pk, optional=flag, submission_under_evaluation_id=target, state=status
            )
            if not flag:
                state.has_assigned_reviews = True
        elif kind == "vote":
            state.voted_submission_ids.add(pk)
        elif kind == "own":
            if not flag:
                state.own_submissions.add(pk)
        else:
            state.submission_count = pk

    if state.voted_submission_ids:
        count = len(state.voted_submission_ids)
        state.project_vote_counts[project.pk] = count
        state.project_votes_left = max(PROJECT_VOTES_PER_PROJECT - count, 0)
    state.has_submission = bool(state.own_submissions)
    return state
