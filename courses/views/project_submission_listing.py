from typing import cast

from django.contrib.auth import get_user_model
from django.core.paginator import Page, Paginator
from django.db.models import Case, Count, IntegerField, OuterRef, Subquery, Value, When
from django.db.models.functions import Coalesce

from courses.models.cohort import resolve_leaderboard_display_name
from courses.models.learner_profile import LearnerProfile
from courses.models.project import (
    PeerReview,
    PeerReviewState,
    ProjectState,
    ProjectSubmission,
    ProjectVote,
)
from courses.services.deadline_availability import project_accepting_reviews
from courses.views.project_submission_display import (
    ProjectSubmissionsDecorationData,
    apply_project_group_headings,
    decorate_project_submissions,
    sort_project_submissions_for_view,
)
from courses.votes import PROJECT_VOTES_PER_PROJECT

PROJECT_SUBMISSIONS_PAGE_SIZE = 25


class _CountOnlySequence:
    """Stands in for the paginated list when only one page's rows are hydrated."""

    def __init__(self, count: int) -> None:
        self._count = count

    def count(self) -> int:
        return self._count

    def __len__(self) -> int:
        return self._count

    def __getitem__(self, item: slice) -> list:
        del item
        return []


class _PublicEnrollmentRef:
    """Lightweight enrollment stand-in for cached anonymous project list rows."""

    __slots__ = ("display_name", "id", "pk")

    def __init__(self, enrollment_id: int, display_name: str) -> None:
        self.id = enrollment_id
        self.pk = enrollment_id
        self.display_name = display_name

    @property
    def public_display_name(self) -> str:
        return self.display_name


class _PublicProjectSubmissionRow:
    """Lightweight submission stand-in built only for the requested page's rows."""

    def __init__(self, row: tuple) -> None:
        (
            pk,
            github_link,
            passed,
            project_score,
            repo_status,
            vote_count,
            review_count,
            enrollment_id,
            enrollment_display_name,
        ) = row
        self.id = pk
        self.pk = pk
        self.github_link = github_link
        self.passed = passed
        self.project_score = project_score
        self.repo_status = repo_status
        self.vote_count = vote_count
        self.review_count = review_count
        self.enrollment_id = enrollment_id
        self.enrollment = _PublicEnrollmentRef(enrollment_id, enrollment_display_name)


def project_submissions_page(
    request,
    project,
    viewer_state,
    submissions_list=None,
    *,
    public_row_tuples: list[tuple] | None = None,
):
    """Decorate, sort and paginate the assignment's submissions for this viewer.

    ``public_row_tuples`` is the ordered list of plain value tuples for
    anonymous visitors (cached per project version): only the requested page's
    25 rows are wrapped and decorated, avoiding pickling and iterating every
    Django ORM model instance.
    """
    if public_row_tuples is not None and not viewer_state.is_authenticated:
        tuple_page = paginate_project_submissions(request, public_row_tuples)
        page_rows = [_PublicProjectSubmissionRow(row) for row in tuple_page.object_list]
        decoration_data = ProjectSubmissionsDecorationData(
            submissions_list=page_rows,
            project=project,
            viewer_state=viewer_state,
        )
        decorate_project_submissions(decoration_data)
        paginator: Paginator = Paginator(
            cast(list, _CountOnlySequence(len(public_row_tuples))),
            PROJECT_SUBMISSIONS_PAGE_SIZE,
        )
        submissions_page = Page(page_rows, tuple_page.number, paginator)
        apply_project_group_headings(submissions_page)
        return submissions_page

    if submissions_list is None:
        # Paginate directly in SQL for authenticated (and uncached) requests so
        # only the requested page's 25 rows run the vote/review subqueries and
        # hydrate lightweight row objects instead of loading every submission
        # in the assignment (400+ rows).
        total = ProjectSubmission.objects.filter(
            project=project,
            volunteer_review_only=False,
        ).count()
        paginator = Paginator(
            cast(list, _CountOnlySequence(total)),
            PROJECT_SUBMISSIONS_PAGE_SIZE,
        )
        page_number = paginator.get_page(request.GET.get("page")).number
        start = (page_number - 1) * PROJECT_SUBMISSIONS_PAGE_SIZE
        end = start + PROJECT_SUBMISSIONS_PAGE_SIZE
        assigned_ids: list[int] = []
        if (
            viewer_state.is_authenticated
            and project_accepting_reviews(project)
            and viewer_state.has_assigned_reviews
        ):
            assigned_ids = [
                sub_id for sub_id, review in viewer_state.review_ids.items() if not review.optional
            ]
        page_tuples = (
            project_submission_row_tuples(
                project,
                offset=start,
                limit=end - start,
                prioritize_ids=assigned_ids,
            )
            if total
            else []
        )
        page_rows = [_PublicProjectSubmissionRow(row) for row in page_tuples]
        decoration_data = ProjectSubmissionsDecorationData(
            submissions_list=page_rows,
            project=project,
            viewer_state=viewer_state,
        )
        decorate_project_submissions(decoration_data)
        submissions_page = Page(page_rows, page_number, paginator)
        apply_project_group_headings(submissions_page)
        return submissions_page

    decoration_data = ProjectSubmissionsDecorationData(
        submissions_list=submissions_list,
        project=project,
        viewer_state=viewer_state,
    )
    decorate_project_submissions(decoration_data)
    sort_project_submissions_for_view(
        submissions_list,
        project=project,
        viewer_state=viewer_state,
    )

    submissions_page = paginate_project_submissions(request, submissions_list)
    apply_project_group_headings(submissions_page)
    return submissions_page


def projects_list_context(course, project, submissions_page, viewer_state):
    page_range = submissions_page.paginator.get_elided_page_range(
        submissions_page.number, on_each_side=1, on_ends=1
    )

    return {
        "course": course,
        "course_family": course.course,
        "project": project,
        "submissions": submissions_page.object_list,
        "submissions_page": submissions_page,
        "page_range": page_range,
        "is_authenticated": viewer_state.is_authenticated,
        "has_submission": viewer_state.has_submission,
        "voted_submission_ids": viewer_state.voted_submission_ids,
        "project_votes_per_project": PROJECT_VOTES_PER_PROJECT,
        "project_votes_left": viewer_state.project_votes_left,
    }


def paginate_project_submissions(request, submissions):
    paginator = Paginator(submissions, PROJECT_SUBMISSIONS_PAGE_SIZE)
    page_number = request.GET.get("page")
    return paginator.get_page(page_number)


def project_submission_row_tuples(
    project,
    *,
    offset: int | None = None,
    limit: int | None = None,
    prioritize_ids: list[int] | None = None,
) -> list[tuple]:
    """Ordered public submission value tuples for an assignment, without ORM hydration."""
    profile_name_subquery = Subquery(
        LearnerProfile.objects.filter(user_id=OuterRef("enrollment__student_id")).values(
            "certificate_name"
        )[:1]
    )
    queryset = _project_submissions_queryset(project, prioritize_ids=prioritize_ids).annotate(
        enrollment_profile_name=profile_name_subquery
    )
    if offset is not None and limit is not None:
        queryset = queryset[offset : offset + limit]
    raw_rows = list(
        queryset.values_list(
            "pk",
            "github_link",
            "passed",
            "project_score",
            "repo_status",
            "vote_count",
            "review_count",
            "enrollment_id",
            "enrollment__display_name",
            "enrollment__display_public_profile",
            "enrollment__student_id",
            "enrollment_profile_name",
        )
    )
    fallback_user_ids = {
        student_id
        for (
            _,
            _,
            _,
            _,
            _,
            _,
            _,
            _,
            _,
            display_public_profile,
            student_id,
            profile_name,
        ) in raw_rows
        if display_public_profile and not (profile_name or "").strip()
    }
    fallback_names: dict[int, str] = {}
    if fallback_user_ids:
        user_model = get_user_model()
        for user_id, first_name, last_name in user_model.objects.filter(
            id__in=fallback_user_ids
        ).values_list("id", "first_name", "last_name"):
            full_name = f"{first_name or ''} {last_name or ''}".strip()
            if full_name:
                fallback_names[user_id] = full_name

    return [
        (
            pk,
            github_link,
            passed,
            project_score,
            repo_status,
            vote_count,
            review_count,
            enrollment_id,
            resolve_leaderboard_display_name(
                display_public_profile=display_public_profile,
                enrollment_display_name=enrollment_display_name,
                profile_name=profile_name,
                user_full_name=fallback_names.get(student_id),
            ),
        )
        for (
            pk,
            github_link,
            passed,
            project_score,
            repo_status,
            vote_count,
            review_count,
            enrollment_id,
            enrollment_display_name,
            display_public_profile,
            student_id,
            profile_name,
        ) in raw_rows
    ]


def project_submission_rows(project) -> list:
    """The assignment's public submission rows, before any viewer decoration."""
    return list(_project_submissions_queryset(project))


def _count_subquery(model, link_field: str, **conditions):
    """One scalar ``COUNT`` per outer submission, without joining the counted rows in.

    The list query used to ``Count()`` votes and peer reviews over joins, which
    multiplied every submission row by its reviews and votes and forced a
    ``GROUP BY`` over the whole assignment before ``LIMIT`` could cut one page
    (intake project-pages-speed: ~80 ms on the prod copy for 415 rows).  A
    correlated subquery keeps the outer query one row per submission and runs
    on the counted table's ``submission`` index only (~11 ms for the same rows).
    """

    counted = (
        model.objects.filter(**{link_field: OuterRef("pk")}, **conditions)
        .order_by()
        .values(link_field)
        .annotate(total=Count("pk"))
        .values("total")
    )
    return Coalesce(Subquery(counted, output_field=IntegerField()), 0)


def _project_submissions_queryset(project, *, prioritize_ids: list[int] | None = None):
    submissions = ProjectSubmission.objects.filter(
        project=project,
        volunteer_review_only=False,
    )
    submissions = submissions.select_related(
        "enrollment",
        "enrollment__student",
        "enrollment__student__learner_profile",
    )
    submissions = submissions.annotate(
        vote_count=_count_subquery(ProjectVote, "submission"),
        review_count=_count_subquery(
            PeerReview,
            "submission_under_evaluation",
            state=PeerReviewState.SUBMITTED.value,
        ),
    )

    order_field = (
        "-project_score" if project.state == ProjectState.COMPLETED.value else "-submitted_at"
    )
    if prioritize_ids:
        submissions = submissions.annotate(
            _review_priority=Case(
                When(pk__in=prioritize_ids, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        return submissions.order_by("_review_priority", order_field)

    return submissions.order_by(order_field)
