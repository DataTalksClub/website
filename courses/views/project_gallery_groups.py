"""Cross-cohort project submissions for the family-wide and site-wide galleries.

The unified gallery uses this query at site, course-family, and cohort scope.
The wider scopes answer "what did people build across an entire course
family" and "what did people build anywhere on the site", so they read
:class:`~courses.models.project.ProjectSubmission` rows across many cohorts
(and, site-wide, many families) instead of scoping to one cohort.

Both galleries once folded real submissions behind something smaller: the
family gallery behind project-type rows with only a submission count, the
site gallery behind per-family/per-cohort ``<details>`` disclosures. Readers
said neither was what they meant by "individual project submissions", so
both now read ``ProjectSubmission`` directly and list real rows, flat and
newest-cohort-first -- ``family_project_submissions`` for one family,
``site_project_submissions`` generalizing that one level up to every visible
family, the same way the module's previous grouping helpers generalized from
one family to the whole site. Both exclude volunteer-review-only submissions
and annotate the same public fields (``vote_count``, ``display_score``) at
every scope.

Both return querysets, not lists, so a caller can paginate without first
materializing every submission the site (or one family) has ever collected --
a multi-year family can hold thousands, and the site holds every family's.
"""

from django.core.paginator import Page, Paginator
from django.db.models import (
    BooleanField,
    Case,
    Exists,
    F,
    Func,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Concat, Length, Lower, StrIndex, Substr

from courses.models.cohort import Cohort, Course
from courses.models.project import (
    UNAVAILABLE_REPO_STATUSES,
    PeerReview,
    PeerReviewState,
    ProjectState,
    ProjectSubmission,
    ProjectVote,
    RepoStatus,
)
from courses.models.project_repo_enrichment import ProjectRepoEnrichment


def _related_count(model, link_field: str, **conditions):
    """Count ``model`` rows pointing at the outer submission, as a scalar subquery.

    A correlated subquery instead of ``Count()`` over a join: joining votes
    and peer reviews multiplied every submission row by its reviews and
    votes, which forced a ``GROUP BY`` over the *whole* gallery (thousands of
    rows, every selected column) before ``LIMIT`` could cut one page, and
    made the paginator's ``COUNT(*)`` group the same fan-out.  The subquery
    keeps the outer query one row per submission, so counting needs no
    grouping and PostgreSQL evaluates the subquery only for the rows it
    returns (or sorts by, for "most voted").
    """

    # ``Func(COUNT)`` rather than ``Count()``: an aggregate would make Django
    # add a GROUP BY to the subquery; a bare COUNT over the correlated rows
    # always returns exactly one row, 0 when nothing matches.
    counted = (
        model.objects.filter(**{link_field: OuterRef("pk")}, **conditions)
        .order_by()
        .annotate(total=Func(F("pk"), function="COUNT"))
        .values("total")
    )
    return Subquery(counted, output_field=IntegerField())


def _repo_slug_annotation():
    """The lowercased 'owner/name' slug of a submission's GitHub link, in SQL.

    Lets a queryset match repositories by identity without materializing rows
    in Python. Links that are not GitHub URLs degrade to a harmless value that
    matches no real slug.
    """

    link = Lower("github_link")
    path = Substr(link, StrIndex(link, Value("github.com/")) + 11)
    owner_slash = StrIndex(Concat(path, Value("/")), Value("/"))
    rest = Concat(Substr(path, owner_slash + Value(1)), Value("/"))
    return Substr(path, Value(1), owner_slash + StrIndex(rest, Value("/")) - Value(1))


def _with_repository_state(submissions):
    """Annotate ``repo_slug_norm`` and ``repo_gone``.

    ``repo_gone`` is the internal mark for a repository the availability
    checker (``ProjectSubmission.repo_status``) or, before its first verdict,
    the enrichment found deleted, private or otherwise unreachable. The
    galleries keep those rows (they are cohort history) unless the reader
    ticks "Hide unavailable", and list them after every available repository,
    whatever order the reader picked.
    """

    # A clone URL ("…/name.git") names the same repository as its page URL.
    submissions = submissions.annotate(repo_slug_raw=_repo_slug_annotation()).annotate(
        repo_slug_norm=Case(
            When(
                repo_slug_raw__endswith=".git",
                then=Substr("repo_slug_raw", 1, Length("repo_slug_raw") - 4),
            ),
            default=F("repo_slug_raw"),
        )
    )
    # The checker's own status (ProjectSubmission.repo_status) wins; a
    # repository it has not classified yet falls back to the enrichment's flag.
    return submissions.annotate(
        repo_gone=Case(
            When(repo_status__in=UNAVAILABLE_REPO_STATUSES, then=Value(True)),
            When(repo_status=RepoStatus.AVAILABLE, then=Value(False)),
            default=Exists(
                ProjectRepoEnrichment.objects.filter(
                    is_unavailable=True, repo_lower=OuterRef("repo_slug_norm")
                )
            ),
            output_field=BooleanField(),
        )
    )


def _public_annotations():
    """Public gallery facts, one scalar subquery each (no join fan-out).

    ``review_count`` means completed peer reviews received by this submission.
    Assigned-but-unsubmitted reviews are not scores and are deliberately excluded.
    """

    return {
        "vote_count": _related_count(ProjectVote, "submission"),
        "review_count": _related_count(
            PeerReview,
            "submission_under_evaluation",
            state=PeerReviewState.SUBMITTED.value,
        ),
        "display_score": _submission_display_score(),
    }


def paginate_submissions(submissions, page_number, per_page: int) -> Page:
    """Cut one gallery page in two narrow steps instead of one wide one.

    The ordering of the full gallery spans the cohort, the family and the
    submission, so the database must sort every matching row before it can
    return a page.  Sorting only primary keys keeps that sort small (the
    wide rows -- every cohort, family and enrollment column -- would
    otherwise be carried through it); the page's ``per_page`` rows are then
    loaded with their ``select_related`` columns and annotations by primary
    key, and returned in the sorted order.  The paginator's count runs on the
    same narrow queryset, so it is a plain ``COUNT(*)`` with no join to the
    related rows at all.

    Returns a ``Page`` whose ``object_list`` is the list of hydrated rows, so
    callers and templates use it exactly like a normal page.
    """

    paginator = Paginator(submissions.values_list("pk", flat=True), per_page)
    page = paginator.get_page(page_number)
    page_ids = list(page.object_list)
    rows = submissions.order_by().filter(pk__in=page_ids).in_bulk() if page_ids else {}
    page.object_list = [rows[pk] for pk in page_ids if pk in rows]
    return page


def _submission_display_score():
    """The score to show for a submission.

    A value of -1 means the assignment is not completed yet, which the gallery
    renders as ungraded rather than as a real score.
    """

    completed_project_score = When(
        project__state=ProjectState.COMPLETED.value,
        then="project_score",
    )
    unscored_project_score = Value(-1)
    return Case(
        completed_project_score,
        default=unscored_project_score,
        output_field=IntegerField(),
    )


def family_project_submissions(family: Course):
    """Every project submission across every visible cohort of ``family``, as
    one flat, newest-cohort-first queryset of individual submissions -- not
    project-type rows with a count.

    A flat list of project *types* (``Project`` rows, one per assignment,
    annotated with a submission count) still is not "individual project
    submissions" -- readers said so about the list this function replaces.
    This instead reads ``ProjectSubmission`` directly, across every visible
    cohort, ordered newest cohort first, then by project and submission time.
    It excludes
    volunteer-review-only submissions, matching that page's own filter, and
    annotates the same public fields (``vote_count``, ``display_score``) so
    this adds no new visibility beyond what a single cohort's catalogue
    already shows.

    ``select_related`` on ``project__course`` lets a caller read
    ``submission.project.course`` as the submission's cohort without another
    query per row -- ``Project.course`` is the cohort, confusingly named; see
    ``courses/models/project.py``.
    """

    cohort_ids = Cohort.objects.filter(course=family, visible=True).values_list("id", flat=True)
    submissions = ProjectSubmission.objects.filter(
        project__course_id__in=cohort_ids,
        volunteer_review_only=False,
    ).select_related(
        "project",
        "project__course",
        "enrollment",
        "enrollment__student",
        "enrollment__student__learner_profile",
    )
    submissions = _with_repository_state(submissions.annotate(**_public_annotations()))
    return submissions.order_by(
        "repo_gone",
        "-project__course__year",
        "-project__course_id",
        "project_id",
        "submitted_at",
    )


def has_repository_link_q() -> Q:
    """Submissions that carry a repository link at all (not empty or blank)."""

    return ~Q(github_link__regex=r"^\s*$")


def site_project_submissions(
    *,
    include_counts: bool = True,
    include_repo_state: bool = True,
    select_related_rows: bool = True,
):
    """Every project submission anywhere on the site, across every visible
    family and every visible cohort, as one flat, newest-cohort-first
    queryset of individual submissions.

    Generalizes :func:`family_project_submissions` one level up: every
    visible family's every visible cohort, instead of one family's. Within
    the same cohort year, ties break by family title so same-year cohorts
    across different families group together in the reading order rather
    than interleaving arbitrarily.

    This one function backs the canonical site-wide gallery and its
    course/cohort filter scopes. It deliberately does not filter to passed
    submissions: the view applies that gate for broad discovery, while a
    complete course+cohort selection retains the old cohort listing's
    ungraded/failed rows. See ``courses/views/site_project_gallery.py``.

    ``select_related`` reaches two hops past the submission's own project --
    ``project__course`` is the cohort, ``project__course__course`` is that
    cohort's family (``Cohort.course`` -- confusingly named; see
    ``courses/models/project.py`` and ``courses/models/cohort.py``) -- so a
    caller can read both without another query per row. Callers that only
    project values (ordered PKs, course index, choice facets) can set
    ``include_counts=False`` / ``include_repo_state=False`` /
    ``select_related_rows=False`` to skip unused correlated subqueries and
    wide joins.
    """

    cohort_ids = Cohort.objects.filter(course__visible=True, visible=True).values_list(
        "id", flat=True
    )
    submissions = ProjectSubmission.objects.filter(
        project__course_id__in=cohort_ids,
        volunteer_review_only=False,
    )
    if select_related_rows:
        submissions = submissions.select_related(
            "project",
            "project__course",
            "project__course__course",
            "enrollment",
            "enrollment__student",
            "enrollment__student__learner_profile",
        )
    # A submission with no repository link has nothing to show (owner,
    # 2026-12-09): it is left out of the rows and every count. A repository
    # that existed and was later deleted still has its link and stays.
    submissions = submissions.filter(has_repository_link_q())
    if include_counts:
        submissions = submissions.annotate(**_public_annotations())
    elif include_repo_state:
        submissions = submissions.annotate(display_score=_submission_display_score())
    if not include_repo_state:
        return submissions
    submissions = _with_repository_state(submissions)
    return submissions.order_by(
        "repo_gone",
        "-project__course__year",
        "project__course__course__title",
        "-project__course_id",
        "-display_score",
        "project_id",
        "submitted_at",
    )
