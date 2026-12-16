from dataclasses import dataclass, field

from django.db.models import Aggregate, BooleanField, Count, JSONField, OuterRef, Subquery, Value
from django.db.models.functions import JSONObject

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


class GalleryJSONAggregate(Aggregate):
    function = "JSONB_AGG"
    output_field = JSONField()

    def as_sqlite(self, compiler, connection, **extra_context):
        # Mark JSONField text as JSON so SQLite aggregates its values without
        # turning arrays and objects into strings.
        return self.as_sql(
            compiler,
            connection,
            function="JSON_GROUP_ARRAY",
            template="%(function)s(JSON(%(expressions)s))",
            **extra_context,
        )


def with_project_viewer(projects, user_id):
    """Fetch only this member's assignments, votes and submissions, without join fan-out."""

    def rows(query, group, **fields):
        return Subquery(
            query.order_by()
            .values(group)
            .annotate(payload=GalleryJSONAggregate(JSONObject(**fields)))
            .values("payload")
        )

    return projects.annotate(
        viewer_id=Value(user_id),
        viewer_reviews=rows(
            PeerReview.objects.filter(
                reviewer__project=OuterRef("pk"),
                reviewer__student_id=user_id,
                submission_under_evaluation__project=OuterRef("pk"),
            ),
            "reviewer__project_id",
            pk="pk",
            target="submission_under_evaluation_id",
            optional="optional",
            state="state",
        ),
        viewer_votes=rows(
            ProjectVote.objects.filter(voter_id=user_id, submission__project=OuterRef("pk")),
            "submission__project_id",
            pk="submission_id",
        ),
        viewer_submissions=rows(
            ProjectSubmission.objects.filter(project=OuterRef("pk"), student_id=user_id),
            "project_id",
            pk="pk",
            volunteer="volunteer_review_only",
        ),
        viewer_total=Subquery(
            ProjectSubmission.objects.filter(project=OuterRef("pk"), volunteer_review_only=False)
            .order_by()
            .values("project_id")
            .annotate(total=Count("pk"))
            .values("total")
        ),
    )


def project_viewer_state(project, course, user):
    del course
    state = ProjectViewerState(set(), {}, PROJECT_VOTES_PER_PROJECT)
    if not user.is_authenticated:
        return state
    if getattr(project, "viewer_id", None) != user.pk:
        return _live_viewer_state(project, user, state)
    state.is_authenticated = True
    state.submission_count = project.viewer_total or 0
    for row in project.viewer_reviews or ():
        target = row["target"]
        state.review_ids[target] = PeerReview(
            pk=row["pk"],
            optional=bool(row["optional"]),
            submission_under_evaluation_id=target,
            state=row["state"],
        )
        if not row["optional"]:
            state.has_assigned_reviews = True
    state.voted_submission_ids = {row["pk"] for row in project.viewer_votes or ()}
    state.own_submissions = {
        row["pk"] for row in project.viewer_submissions or () if not row["volunteer"]
    }

    if state.voted_submission_ids:
        count = len(state.voted_submission_ids)
        state.project_vote_counts[project.pk] = count
        state.project_votes_left = max(PROJECT_VOTES_PER_PROJECT - count, 0)
    state.has_submission = bool(state.own_submissions)
    return state


def _live_viewer_state(project, user, state):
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
