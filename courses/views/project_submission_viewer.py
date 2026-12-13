from dataclasses import dataclass, field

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
    vote_state = _project_viewer_vote_state(project, course, user)
    state = ProjectViewerState(
        voted_submission_ids=vote_state["voted_submission_ids"],
        project_vote_counts=vote_state["project_vote_counts"],
        project_votes_left=vote_state["project_votes_left"],
    )

    if not user.is_authenticated:
        return state

    state.is_authenticated = True
    student_submissions, own_submissions = _project_viewer_student_submissions(project, user)
    review_ids, has_assigned_reviews = _project_viewer_reviews(
        project,
        student_submissions,
    )

    state.review_ids = review_ids
    state.own_submissions = own_submissions
    state.has_submission = len(own_submissions) > 0
    state.has_assigned_reviews = has_assigned_reviews
    return state


def _project_viewer_vote_state(project, course, user):
    del course
    if not user.is_authenticated:
        return {
            "voted_submission_ids": set(),
            "project_vote_counts": {},
            "project_votes_left": PROJECT_VOTES_PER_PROJECT,
        }
    # Scope to this project directly: the list page only renders this
    # project's submissions and only checks this project's vote count, so
    # joining ``courses_project`` across the whole cohort is unnecessary.
    voted_submission_ids = set(
        ProjectVote.objects.filter(
            voter=user,
            submission__project=project,
        ).values_list("submission_id", flat=True)
    )
    project_vote_count = len(voted_submission_ids)
    project_vote_counts = {project.id: project_vote_count} if project_vote_count else {}
    project_votes_left = max(
        PROJECT_VOTES_PER_PROJECT - project_vote_count,
        0,
    )
    return {
        "voted_submission_ids": voted_submission_ids,
        "project_vote_counts": project_vote_counts,
        "project_votes_left": project_votes_left,
    }


def _project_viewer_student_submissions(project, user):
    rows = list(
        ProjectSubmission.objects.filter(project=project, student=user).values_list(
            "id", "volunteer_review_only"
        )
    )
    student_submission_ids = [pk for pk, _ in rows]
    own_submissions = {pk for pk, volunteer_only in rows if not volunteer_only}
    return student_submission_ids, own_submissions


def _project_viewer_reviews(project, student_submission_ids):
    if not student_submission_ids:
        return {}, False
    review_ids = {}
    has_assigned_reviews = False
    reviews = PeerReview.objects.filter(
        reviewer_id__in=student_submission_ids,
        submission_under_evaluation__project=project,
    )
    for review in reviews:
        eval_id = review.submission_under_evaluation_id
        review_ids[eval_id] = review
        if not review.optional:
            has_assigned_reviews = True

    return review_ids, has_assigned_reviews
